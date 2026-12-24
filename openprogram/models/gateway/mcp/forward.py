"""MCP servers OpenProgram is signed in to, lent to agents through the gateway.

After yetone/magpie ``internal/gateway/mcp.go`` (``mcpProxy``,
``mcpRefused``, ``mcpHop``), ``internal/library/mcp_signin.go``
(``through``) and ``internal/mcpauth/mcpauth.go`` (``Token``, ``Renew``,
``renew``, ``dead``, ``Rejected``) (MIT License, Copyright (c) yetone).

A remote MCP server that asks for an OAuth sign-in is signed in to once, in
OpenProgram's MCP page (its tokens in ``mcp_tokens/<name>.json``,
``extensions/mcp/token_storage.py``, reached through ``mcp_port``), and an agent given it reaches it at
the gateway's ``/gateway/mcp/<name>`` (:func:`address`), which adds
OpenProgram's token. Only a streamable HTTP server is lent: an SSE one's
stream names the address to post to, which would have to be rewritten. A
server OpenProgram isn't signed in to is given as it is, and the agent signs
in itself.

The agent speaks to the address as to the server itself (a POST answered
with JSON or an event stream, a GET's event stream, a DELETE that ends the
session, with ``Mcp-Session-Id``): the request goes to the server's own URL
and nowhere else, its headers as they came but for the hop-by-hop ones,
the caller's credential (the agent's gateway key) and what a proxy says of
the caller, with ``Authorization: Bearer`` OpenProgram's access token. A
token about to run out is renewed first, and one the server refuses is
renewed once and the request sent again; a renewal the token endpoint turns
away for good (``invalid_grant``) ends the sign-in until the user signs in
again, and one it rate-limits or can't serve now is waited out, the agent
told for how long. The agent never gets a 401, which would set it signing in
itself at the gateway's address. A request with an ``Origin`` is a web
page's, which is never lent the sign-in.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

_log = logging.getLogger(__name__)

#: Where the gateway lends a server, by its name.
PATH = "/gateway/mcp/"
#: The consumer the requests to the server go out as: the MCP client's own.
CONSUMER = "mcp.configured.http"
#: The largest request body passed on (magpie ``readMCPBody``'s 32 MiB): a
#: body cut at a limit would reach the server as a shorter message.
MAX_BODY = 32 << 20
#: How long the server is given to start answering (magpie's
#: ``ResponseHeaderTimeout``); an event stream then stays open as long as
#: the agent keeps it.
HEADER_SECONDS = 120.0
#: A token this close to running out is renewed first (magpie ``renewLead``).
RENEW_LEAD = 120.0
#: The waits after failed renewals the endpoint named none for (magpie
#: ``retryBase``, ``retryMax``).
RETRY_BASE = 5.0
RETRY_MAX = 300.0

#: Headers a relay doesn't pass on (magpie ``mcpHop``), and what a proxy in
#: front of the gateway says of the caller.
_HOP = frozenset({
    "authorization", "host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te",
    "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding",
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-real-ip",
    "origin",
})
#: Microsoft Entra ID refuses a request that names a resource beside a scope.
_NO_RESOURCE_HOSTS = frozenset({"login.microsoftonline.com", "login.microsoftonline.us",
                                "login.partner.microsoftonline.cn"})
#: Token endpoint errors that mean the refresh token, or the client it was
#: given to, won't be taken again (magpie ``dead``).
_DEAD_CODES = frozenset({"invalid_grant", "invalid_client", "bad_refresh_token", "incorrect_client_credentials"})


class Refused(Exception):
    """Why a request can't be lent the sign-in: its status, and how long to
    wait before asking again, for a 429 or 503."""

    def __init__(self, status: int, message: str, wait: float = 0.0) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.wait = wait


def _expired(name: str) -> Refused:
    # not a 401, which would set the agent signing in itself (magpie mcpRefused)
    return Refused(502, f"OpenProgram's sign-in to the MCP server {name} has run out: "
                        "sign in to it again in OpenProgram's MCP page")


# Which servers are lent

def _storage(name: str):
    from . import port as mcp_port
    return mcp_port.token_storage(name)


def _stored(name: str) -> dict[str, Any]:
    """The server's token file as it is now; ``{}`` for none."""
    return _storage(name).stored()


def _host(url: Any) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _signed_in_to(cfg: Any, data: dict[str, Any]) -> bool:
    """Whether the tokens in ``data`` are a sign-in to ``cfg``'s server: a
    sign-in whose protected resource names another host was made to a server
    of that name at another address (magpie ``SignedIn``'s URL match), and
    its token goes to that host alone."""
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        return False
    resource = _resource(data)
    return not resource or _host(resource) == _host(cfg.url)


def _resource(data: dict[str, Any]) -> str:
    """The protected resource the sign-in was made for, as its metadata named it."""
    discovery = data.get("discovery") if isinstance(data.get("discovery"), dict) else {}
    metadata = discovery.get("protected_resource_metadata")
    resource = metadata.get("resource") if isinstance(metadata, dict) else None
    return resource if isinstance(resource, str) else ""


def lends(cfg: Any) -> bool:
    """Whether the gateway lends ``cfg``'s server (magpie ``through``): one
    over streamable HTTP OpenProgram is signed in to with OAuth."""
    from . import port as mcp_port
    if not cfg.name or not mcp_port.oauth_over_http(cfg):
        return False
    return _signed_in_to(cfg, _stored(cfg.name))


def address(base: str, name: str) -> str:
    """The gateway's address for the server called ``name``, at ``base``."""
    return base.rstrip("/") + PATH + quote(name, safe="")


def _server(name: str) -> Optional[Any]:
    from . import port as mcp_port
    try:
        configs = mcp_port.servers()
    except Exception:  # noqa: BLE001 - no MCP config readable: no server
        return None
    return next((cfg for cfg in configs if cfg.name == name), None)


# The token

_locks: dict[str, asyncio.Lock] = {}
#: The access token whose sign-in ran out, by server (magpie ``Record.Dead``).
_dead: dict[str, str] = {}
#: When a renewal may be tried again, how many failed in a row, and whether
#: the endpoint was unavailable rather than rate limiting (magpie
#: ``RetryAt``, ``RateLimits``, ``RetryUnavailable``).
_cooling: dict[str, tuple[float, int, bool]] = {}


def _lock(name: str) -> asyncio.Lock:
    lock = _locks.get(name)
    if lock is None:
        lock = _locks[name] = asyncio.Lock()
    return lock


def _access(data: dict[str, Any]) -> str:
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    return str(tokens.get("access_token") or "")


def _due(data: dict[str, Any]) -> bool:
    at = data.get("expires_at")
    return isinstance(at, (int, float)) and time.time() + RENEW_LEAD >= at


def _waiting(name: str, data: dict[str, Any], good: bool) -> str:
    """What a request gets while a renewal waits (magpie ``waiting``): the
    token while it hasn't run out and the server hasn't refused it, else
    the wait."""
    at = data.get("expires_at")
    if good and _access(data) and (not isinstance(at, (int, float)) or at > time.time()):
        return _access(data)
    until, _, unavailable = _cooling.get(name, (0.0, 0, False))
    wait = max(until - time.time(), 1.0)
    if unavailable:
        raise Refused(503, f"the MCP server {name}: its sign-in can't be renewed now", wait)
    raise Refused(429, f"the MCP server {name}: renewing its sign-in was refused as too frequent", wait)


def _cool(name: str, after: float, unavailable: bool) -> None:
    """A failed renewal noted: tried again after the wait the endpoint
    named, else the next step of the backoff (magpie ``markRetry``)."""
    _, failures, _ = _cooling.get(name, (0.0, 0, False))
    wait = after if after > 0 else min(RETRY_BASE * (2 ** failures), RETRY_MAX)
    _cooling[name] = (time.time() + max(wait, 1.0), failures + 1, unavailable)


async def token(name: str, cfg: Any) -> str:
    """OpenProgram's access token for the server, renewed first when it is
    about to run out (magpie ``Token``)."""
    data = _stored(name)
    if not _signed_in_to(cfg, data):
        raise Refused(404, f"OpenProgram isn't signed in to an MCP server called {name}: "
                           "sign in to it in OpenProgram's MCP page")
    if _dead.get(name) == _access(data):
        raise _expired(name)
    if not _due(data):
        return _access(data)
    if _cooling.get(name, (0.0, 0, False))[0] > time.time():
        return _waiting(name, data, True)
    return await _renew(name, cfg, lambda current: _due(current), good=True)


async def renew(name: str, cfg: Any, stale: str) -> str:
    """Renews the sign-in the server just refused ``stale`` for, unless
    another request renewed it meanwhile: then the new token (magpie
    ``Renew``)."""
    return await _renew(name, cfg, lambda current: _access(current) == stale, good=False)


def rejected(name: str, access: str) -> None:
    """The server refused a token just renewed: the sign-in has run out
    (magpie ``Rejected``)."""
    _dead[name] = access


async def _renew(name: str, cfg: Any, still, *, good: bool) -> str:
    # The first lock is for this loop's requests, the second for the MCP
    # client and the worker's periodic renewal, which renew the same sign-in.
    async with _lock(name), _storage(name).renewing():
        data = _stored(name)
        if not _signed_in_to(cfg, data):
            raise _expired(name)
        access = _access(data)
        if _dead.get(name) == access:
            raise _expired(name)
        if not still(data):
            return access
        if _cooling.get(name, (0.0, 0, False))[0] > time.time():
            return _waiting(name, data, good)
        tokens = data["tokens"]
        if not tokens.get("refresh_token"):
            _dead[name] = access
            raise _expired(name)
        try:
            status, answer, retry_after = await _token_request(cfg, data)
        except Exception as exc:  # noqa: BLE001 - the endpoint not reached: waited out
            _log.info("MCP server %s: its token endpoint wasn't reached: %s", name, exc)
            _cool(name, 0.0, True)
            return _waiting(name, data, good)
        code = str(answer.get("error") or "") if isinstance(answer, dict) else ""
        if status == 429 or status // 100 == 5:
            _cool(name, retry_after, status // 100 == 5)
            return _waiting(name, data, good)
        if code in _DEAD_CODES or status == 401:
            data = _stored(name)
            if _access(data) != access and _signed_in_to(cfg, data):
                return _access(data)  # another process renewed it with the same refresh token
            _dead[name] = access
            raise _expired(name)
        if status != 200 or not isinstance(answer, dict) or not answer.get("access_token"):
            said = f": {code}" if code else ""
            raise Refused(502, f"the token endpoint of the MCP server {name} answered {status}{said}")
        await _save(name, access, tokens, answer)
        _cooling.pop(name, None)
        return str(answer["access_token"])


async def _save(name: str, old_access: str, old: dict[str, Any], answer: dict[str, Any]) -> None:
    """The renewed tokens in the server's token file, its refresh token kept
    when the endpoint didn't send a new one; a sign-in redone meanwhile is
    left as it is."""
    from mcp.shared.auth import OAuthToken
    if _access(_stored(name)) != old_access:
        return
    fresh = {k: v for k, v in answer.items() if v is not None}
    if not fresh.get("refresh_token") and old.get("refresh_token"):
        fresh["refresh_token"] = old["refresh_token"]
    if not fresh.get("scope") and old.get("scope"):
        fresh["scope"] = old["scope"]
    fresh.setdefault("token_type", "Bearer")
    await _storage(name).set_tokens(OAuthToken.model_validate(fresh))


def _token_endpoint(cfg: Any, data: dict[str, Any]) -> str:
    """Where the sign-in is renewed: the authorization server's token
    endpoint its metadata named, else ``/token`` at its root, as the MCP
    SDK falls back to."""
    discovery = data.get("discovery") if isinstance(data.get("discovery"), dict) else {}
    metadata = discovery.get("oauth_metadata") if isinstance(discovery.get("oauth_metadata"), dict) else {}
    endpoint = metadata.get("token_endpoint")
    if isinstance(endpoint, str) and endpoint:
        return endpoint
    root = discovery.get("auth_server_url") or cfg.url
    return urljoin(str(root), "/token")


async def _token_request(cfg: Any, data: dict[str, Any]) -> tuple[int, Any, float]:
    """The refresh grant at the token endpoint: ``(status, answer, Retry-After seconds)``."""
    tokens = data["tokens"]
    info = data.get("client_info") if isinstance(data.get("client_info"), dict) else {}
    oauth = getattr(cfg, "oauth", None)
    form = {"grant_type": "refresh_token", "refresh_token": str(tokens["refresh_token"])}
    client_id = info.get("client_id") or getattr(oauth, "client_id", None)
    secret = info.get("client_secret") or getattr(oauth, "client_secret", None)
    headers = {"Accept": "application/json"}
    if secret and info.get("token_endpoint_auth_method") == "client_secret_basic":
        pair = f"{quote(str(client_id or ''), safe='')}:{quote(str(secret), safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")
    else:
        if client_id:
            form["client_id"] = str(client_id)
        if secret:
            form["client_secret"] = str(secret)
    resource = _resource(data)
    endpoint = _token_endpoint(cfg, data)
    if resource and _host(endpoint) not in _NO_RESOURCE_HOSTS:
        form["resource"] = resource
    async with _client(endpoint, same_host=_host(endpoint) == _host(cfg.url)) as client:
        reply = await client.post(endpoint, data=form, headers=headers)
        status = reply.status_code
        try:
            answer = reply.json()
        except ValueError:
            answer = None
        return status, answer, _retry_after(reply.headers.get("retry-after", ""))


def _retry_after(value: str) -> float:
    """A Retry-After as seconds from now, at most an hour; 0 for none."""
    value = (value or "").strip()
    if not value:
        return 0.0
    if value.isdigit():
        return min(float(value), 3600.0)
    from email.utils import parsedate_to_datetime
    try:
        return max(min(parsedate_to_datetime(value).timestamp() - time.time(), 3600.0), 0.0)
    except (TypeError, ValueError):
        return 0.0


# The relay

def _client(url: str, *, same_host: bool = True, stream: bool = False):
    """A client for ``url``'s origin alone, as OpenProgram's MCP client
    reaches the server: a server at a private address the user set up is
    reached, and a redirect to another origin is refused, so the token
    stays with the server's own host. An authorization server on another
    host is public (``same_host`` False)."""
    import httpx

    from openprogram.host.security.safe_http import configured_safe_async_client, safe_async_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    if not same_host:
        return safe_async_client("mcp.oauth.sign_in", timeout=30.0)
    exception = OwnerURLException(consumer=CONSUMER, origin=normalize_origin(url))
    timeout = httpx.Timeout(None if stream else 300.0, connect=30.0)
    return configured_safe_async_client(CONSUMER, url, owner_exception=exception, timeout=timeout,
                                        overall_timeout=24 * 3600.0 if stream else 600.0)


def _target(cfg: Any, query: str) -> str:
    """The server's URL with the request's query added to its own."""
    parsed = urlparse(cfg.url.strip())
    if not query:
        return urlunparse(parsed)
    pairs = dict(parse_qsl(parsed.query, keep_blank_values=True))
    pairs.update(dict(parse_qsl(query, keep_blank_values=True)))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def _outgoing(headers: Any) -> dict[str, str]:
    """The request's headers as the server is sent them: not the hop ones,
    nor the caller's gateway key."""
    from ..keys import verify_gateway_key
    out: dict[str, str] = {}
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in _HOP:
            continue
        if lowered in ("x-api-key", "x-goog-api-key") and verify_gateway_key(value):
            continue
        out[name] = value
    return out


def _plain(status: int, message: str, wait: float = 0.0):
    from fastapi.responses import PlainTextResponse
    headers = {"Retry-After": str(max(int(wait), 1))} if status in (429, 503) and wait else None
    return PlainTextResponse(message + "\n", status_code=status, headers=headers)


async def forward(request: Any, name: str):
    """``/gateway/mcp/<name>`` (magpie ``mcpProxy``): the request to the
    server OpenProgram is signed in to, with its token, and the server's
    answer back as it came, an event stream as it streams."""
    from fastapi.responses import StreamingResponse

    if request.headers.get("origin"):
        # a web page can make a browser send a request here too
        return _plain(403, "OpenProgram lends its MCP sign-ins to agents, not to web pages")
    cfg = _server(name)
    if cfg is None or not lends(cfg):
        return _plain(404, f"OpenProgram isn't signed in to an MCP server called {name}: "
                           "sign in to it in OpenProgram's MCP page")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return _plain(413, f"the request body is larger than {MAX_BODY >> 20} MiB")
    body = await request.body()
    if len(body) > MAX_BODY:
        return _plain(413, f"the request body is larger than {MAX_BODY >> 20} MiB")
    try:
        access = await token(name, cfg)
    except Refused as refused:
        return _plain(refused.status, refused.message, refused.wait)
    url = _target(cfg, request.url.query)
    headers = _outgoing(request.headers)
    client = _client(url, stream=True)

    async def send(bearer: str):
        sent = client.build_request(request.method, url, headers={**headers, "Authorization": f"Bearer {bearer}"},
                                    content=body or None)
        return await asyncio.wait_for(client.send(sent, stream=True), HEADER_SECONDS)

    try:
        try:
            reply = await send(access)
            if reply.status_code == 401:
                await reply.aclose()
                fresh = await renew(name, cfg, access)
                reply = await send(fresh)
                if reply.status_code == 401:
                    # a token just renewed and refused all the same: the sign-in has run out
                    rejected(name, fresh)
        except Refused as refused:
            await client.aclose()
            return _plain(refused.status, refused.message, refused.wait)
        except Exception as exc:  # noqa: BLE001 - the server not reached
            await client.aclose()
            if getattr(exc, "reason", "") == "METHOD_FORBIDDEN":
                return _plain(405, f"the MCP server {name} is lent GET and POST requests")
            if isinstance(exc, asyncio.TimeoutError):
                exc = TimeoutError(f"no answer in {int(HEADER_SECONDS)} s")
            _log.info("MCP server %s: %s", name, exc)
            return _plain(502, f"couldn't reach the MCP server {name}: {exc}")
    except BaseException:
        await client.aclose()
        raise
    if reply.status_code == 401:
        # the agent would start a sign-in of its own, at the gateway's address
        await reply.aclose()
        await client.aclose()
        return _plain(502, _expired(name).message)
    out = {k: v for k, v in reply.headers.items()
           if k.lower() not in _HOP and k.lower() not in ("www-authenticate", "content-encoding")}

    async def chunks():
        # each chunk as it comes: an event stream's headers go at once, and
        # its events as the server sends them; the server's stream ends with
        # the agent's
        try:
            async for chunk in reply.aiter_bytes():
                yield chunk
        except Exception as exc:  # noqa: BLE001 - the server's stream broke off: so does the agent's
            _log.info("MCP server %s: the answer broke off: %s", name, exc)
        finally:
            await reply.aclose()
            await client.aclose()

    return StreamingResponse(chunks(), status_code=reply.status_code, headers=out)
