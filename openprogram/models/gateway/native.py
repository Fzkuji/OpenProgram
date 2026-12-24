"""A provider's own API through the gateway: ``/v1/openprogram/native/{provider}/{path}``.

After yetone/magpie ``internal/gateway/native.go`` (``native``,
``nativeArk``, ``nativeArkPath``, ``nativeAny``, ``nativeKeyed``,
``nativeProto``, ``nativeTarget``, ``nativeQuery``, ``nativeDropped``,
``proxyIdentity``, ``nativeAnswerDropped``, ``nativeSniffed``) and
``sniff.go`` (``usageSniffer``) (MIT License, Copyright (c) yetone).

``/v1/images/generations`` and ``/v1/videos`` take OpenAI's shape and pass
on the vendor fields they don't read, but a vendor's API grows faster than
the gateway maps it. A caller who wants all of it asks
``<METHOD> /gateway/openai/v1/openprogram/native/<provider>/<path>`` (GET,
POST, PUT, PATCH or DELETE), and the request goes to the provider's host at
``/<path>`` as the caller wrote it (not under the configured base's ``/v1``
or ``/api/v3``: a vendor's API has v2 paths too), the body and query as they
came, with OpenProgram's API key for the provider put in as the provider
takes it; the answer comes back as it came, a stream as it arrives. So every
API a key of the user's reaches is relayed without handing the key out:

* an API key's provider only (:func:`keyed`): an enabled provider
  OpenProgram holds a key for, never a sign-in's token, a cloud's own
  credentials (Bedrock) or another OpenProgram (whose key is a gateway key,
  and whose own routes are the gateway's);
* a path that stays on the provider's host (:func:`target`): no ``.`` or
  ``..`` segment, encoded or not, no scheme, no second host;
* the caller's own auth headers (and its gateway key in ``?key=``) never go
  on, nor what a proxy in front of OpenProgram says of the caller
  (:func:`header_dropped`); the vendor's cookies and hop headers don't come
  back;
* a model the body names that is turned off in OpenProgram is refused 403;
* each request with an answer below 400 is counted in the usage ledger as
  the agent's, with the tokens its answer says when it says them
  (:class:`UsageSniffer`: Chat Completions, Responses, Messages and
  Gemini's, a whole JSON answer or a stream).

Volcengine Ark's images and video tasks at their short paths under the key's
base (``images/generations``, ``contents/generations/tasks[/<id>]``,
:func:`ark_path`) are served as they were first: the path joined to the
base (``…/api/v3``), the body a JSON object.

OpenProgram's gateway keys are never held to some models or a budget
(``key_scope.py``), so no key is refused this route for being held.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping, Optional
from urllib.parse import unquote, urlparse, urlunparse

from .conversion import GatewayError

_log = logging.getLogger(__name__)

#: Where a provider's own API is reached, under ``/gateway/openai``.
PATH = "/v1/openprogram/native/"
#: The methods the route takes (magpie ``nativeMethods``).
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
#: The largest request body passed on (magpie ``defaultBodyLimit``).
MAX_BODY = 512 << 20
#: How long a vendor may take to answer, and to go silent in a stream.
TIMEOUT = 600.0
#: The safe HTTP consumer the requests go out as.
CONSUMER = "provider.native_api"
#: APIs whose credential is no API key the route can send.
_UNKEYED_APIS = frozenset({"bedrock-converse-stream", "gemini-subscription", "openai-codex"})
#: Ark video task ids (magpie ``idPart``).
_ID_PART = re.compile(r"^[A-Za-z0-9_-]+$")
#: A first segment that reads as a URL's scheme (magpie ``schemeLike``).
_SCHEME_LIKE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
#: A percent sign that escapes nothing.
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")

#: The caller's headers that never go to the vendor (magpie ``nativeDropped``).
DROPPED = frozenset({
    "authorization", "proxy-authorization", "x-api-key", "api-key", "x-goog-api-key", "cookie",
    "host", "origin", "referer",
    "connection", "proxy-connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade",
    "content-length", "accept-encoding", "user-agent",
})
#: The vendor's answer headers that don't come back (magpie
#: ``nativeAnswerDropped``); the length and encoding go too, as the body
#: comes back decoded.
ANSWER_DROPPED = frozenset({
    "connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "proxy-authenticate",
    "set-cookie", "alt-svc", "strict-transport-security", "content-length", "content-encoding",
})
#: What a proxy says of the caller's address (magpie ``forwardHeaders``, ``proxyIdentity``).
_PROXY_IDENTITY = frozenset({"forwarded", "via", "x-real-ip", "true-client-ip", "x-client-ip",
                             "x-original-forwarded-for"})
_PROXY_PREFIXES = ("x-forwarded-", "cf-", "tailscale-", "x-hc-")
#: The gateway's own headers, and the browser's, which stay here.
_OWN_PREFIXES = ("x-openprogram-", "x-magpie-", "sec-")


# The provider and the target

def keyed(provider: str) -> str:
    """OpenProgram's API key for ``provider`` when the route may send it
    (magpie ``nativeKeyed``), ``""`` when it may not: a provider reached
    with no key, a sign-in, a cloud's own credentials, or another
    OpenProgram."""
    from . import media, remote_openprogram
    if remote_openprogram.is_remote_id(provider) or media._api(provider) in _UNKEYED_APIS:
        return ""
    from openprogram.models.auth.resolver import resolve_store_api_key_sync
    try:
        return resolve_store_api_key_sync(provider) or ""
    except Exception:  # noqa: BLE001 - a key that can't be read is none
        return ""


def ark_path(method: str, path: str) -> bool:
    """A path under an Ark key's base (``/api/v3``) the route serves as it
    first did (magpie ``nativeArkPath``): images, and video tasks (create,
    list, get, cancel or delete)."""
    if path == "images/generations":
        return method == "POST"
    if path == "contents/generations/tasks":
        return method in ("POST", "GET")
    task = path.removeprefix("contents/generations/tasks/")
    if task != path and _ID_PART.match(task):
        return method in ("GET", "DELETE")
    return False


def target(base: str, raw: str, query: str) -> str:
    """``raw``, the path after the provider as the caller escaped it, at
    ``base``'s host: scheme and host from ``base``, nothing of its path
    (magpie ``nativeTarget``). It refuses what could leave the host or climb
    out of the path: an empty path, a ``.`` or ``..`` segment (encoded too,
    and across an encoded slash), a backslash, a second leading slash, a
    scheme or ``://``."""
    parsed = urlparse(base or "")
    if not parsed.netloc or parsed.scheme not in ("http", "https"):
        raise GatewayError(400, "invalid_request", f"the provider's base URL {base!r} names no host")
    try:
        if _BAD_ESCAPE.search(raw):
            raise ValueError("a % not followed by two hex digits")
        path = unquote(raw, errors="strict")
    except ValueError as exc:
        raise GatewayError(400, "invalid_request", f"the path isn't escaped right: {exc}") from exc
    if not path or path.startswith("/") or "\\" in path or "\x00" in path or "://" in path:
        raise GatewayError(400, "invalid_request",
                           "the path is the provider's own, after its host: one that is empty, starts with a "
                           "slash, holds a backslash or names a URL is refused")
    segments = path.split("/")
    if _SCHEME_LIKE.match(segments[0]):
        raise GatewayError(400, "invalid_request",
                           "the path is the provider's own, after its host: an absolute URL is refused")
    if any(segment in (".", "..") for segment in segments):
        raise GatewayError(400, "invalid_request",
                           'the path is the provider\'s own, after its host: a "." or ".." segment is refused')
    url = urlunparse((parsed.scheme, parsed.netloc, "/" + raw, "", query, ""))
    back = urlparse(url)
    if back.netloc != parsed.netloc or back.scheme != parsed.scheme:
        raise GatewayError(400, "invalid_request", "the path is the provider's own, after its host: it named another")
    return url


def query_without_key(raw: str) -> str:
    """The caller's query without its gateway key (``?key=``), as it came
    otherwise (magpie ``nativeQuery``)."""
    if not raw or "key=" not in raw:
        return raw
    kept = []
    for pair in raw.split("&"):
        name = pair.split("=", 1)[0]
        if unquote(name.replace("+", " ")) == "key":
            continue
        kept.append(pair)
    return "&".join(kept)


def header_dropped(name: str) -> bool:
    """A caller's header that never goes to the vendor (magpie
    ``nativeHeaderDropped``, ``proxyIdentity``): its auth, the hop's own,
    the browser's, the gateway's, and what a proxy or tunnel in front of
    OpenProgram says of the caller."""
    lower = name.lower()
    return (lower in DROPPED or lower in _PROXY_IDENTITY or lower.startswith(_PROXY_PREFIXES)
            or lower.startswith(_OWN_PREFIXES))


def signed(api: str, key: str, headers: dict[str, str]) -> dict[str, str]:
    """``headers`` with the key put in as the provider's API takes it (magpie
    ``Provider.Sign``): Anthropic's ``x-api-key`` (and its version, when the
    caller named none), Google's ``x-goog-api-key``, Azure's ``api-key``,
    else a bearer token."""
    out = dict(headers)
    if not key:
        return out
    if api == "anthropic-messages":
        out["x-api-key"] = key
        if not any(name.lower() == "anthropic-version" for name in out):
            out["anthropic-version"] = "2023-06-01"
    elif api == "google-generative-ai":
        out["x-goog-api-key"] = key
    elif api.startswith("azure-"):
        out["api-key"] = key
    else:
        out["Authorization"] = f"Bearer {key}"
    return out


def sniffed(api: str, path: str) -> str:
    """The protocol an answer at ``path`` is read for usage as (magpie
    ``nativeSniffed``): ``responses``, ``anthropic``, ``gemini`` or ``chat``."""
    if path.endswith("/responses") or path == "responses":
        return "responses"
    if path.endswith("/messages") or path == "messages":
        return "anthropic"
    if ":generateContent" in path or ":streamGenerateContent" in path:
        return "gemini"
    if api == "anthropic-messages":
        return "anthropic"
    if api == "google-generative-ai":
        return "gemini"
    return "chat"


def _model_off(provider: str, model_id: str) -> bool:
    """A model in the provider's list that is turned off in OpenProgram."""
    from . import key_scope
    return bool(model_id) and key_scope.key_allows(None, f"{provider}/{model_id}") == key_scope.DISABLED


def _body_model(body: bytes) -> str:
    """The model a JSON body names, ``""`` for none (32 MiB at most is read)."""
    trimmed = (body or b"").strip()
    if not trimmed.startswith(b"{") or len(trimmed) > 32 << 20:
        return ""
    try:
        data = json.loads(trimmed)
    except ValueError:
        return ""
    model = data.get("model") if isinstance(data, dict) else None
    return model if isinstance(model, str) else ""


# Usage

@dataclass
class Counted:
    """What an answer says it used."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    served: str = ""

    def any(self) -> bool:
        return bool(self.input or self.output or self.cache_read or self.cache_write)


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


@dataclass
class UsageSniffer:
    """Reads an answer on its way past for the usage it says (magpie
    ``usageSniffer``): a JSON answer whole (8 MiB at most), a stream an
    event at a time."""

    protocol: str
    sse: bool
    counted: Counted = field(default_factory=Counted)
    _buf: bytearray = field(default_factory=bytearray)
    _data: list[bytes] = field(default_factory=list)
    _over: bool = False

    @classmethod
    def for_answer(cls, protocol: str, content_type: str) -> Optional["UsageSniffer"]:
        kind = (content_type or "").lower()
        if "json" not in kind and not kind.startswith("text/event-stream"):
            return None
        return cls(protocol, kind.startswith("text/event-stream"))

    def write(self, chunk: bytes) -> None:
        if not self.sse:
            if self._over or len(self._buf) + len(chunk) > 8 << 20:
                self._over = True
                self._buf = bytearray()
                return
            self._buf.extend(chunk)
            return
        self._buf.extend(chunk)
        while True:
            at = self._buf.find(b"\n")
            if at < 0:
                break
            self._line(bytes(self._buf[:at]).rstrip(b"\r"))
            del self._buf[:at + 1]
        if len(self._buf) > 1 << 20:  # a runaway line is not one to use
            self._buf = bytearray()
            self._data = []

    def _line(self, line: bytes) -> None:
        if not line:
            self._flush()
            return
        if line.startswith(b"data:"):
            self._data.append(line[5:].strip())

    def _flush(self) -> None:
        if not self._data:
            return
        data, self._data = b"\n".join(self._data), []
        self._read(data)

    def _read(self, data: bytes) -> None:
        try:
            event = json.loads(data)
        except ValueError:
            return
        if isinstance(event, dict):
            read_usage(self.protocol, event, self.counted)

    def usage(self) -> Counted:
        if self.sse:
            if self._buf:
                self._line(bytes(self._buf).rstrip(b"\r"))
                self._buf = bytearray()
            self._flush()
        elif not self._over and self._buf:
            self._read(bytes(self._buf))
            self._buf = bytearray()
        return self.counted


def read_usage(protocol: str, event: dict[str, Any], into: Counted) -> None:
    """The usage one event or whole answer of ``protocol`` says, kept in
    ``into``: each count the most any event said, as a stream may say it
    more than once (Anthropic's ``message_start`` and ``message_delta``)."""
    def keep(input_: int, output: int, cache_read: int = 0, cache_write: int = 0) -> None:
        into.input = max(into.input, input_)
        into.output = max(into.output, output)
        into.cache_read = max(into.cache_read, cache_read)
        into.cache_write = max(into.cache_write, cache_write)

    def served(value: Any) -> None:
        if isinstance(value, str) and value:
            into.served = value

    if protocol == "gemini":
        meta = event.get("usageMetadata")
        if isinstance(meta, dict):
            cached = _int(meta.get("cachedContentTokenCount"))
            keep(max(_int(meta.get("promptTokenCount")) - cached, 0),
                 _int(meta.get("candidatesTokenCount")) + _int(meta.get("thoughtsTokenCount")), cached)
        served(event.get("modelVersion"))
        return
    if protocol == "anthropic":
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for usage in (message.get("usage"), event.get("usage")):
            if isinstance(usage, dict):
                keep(_int(usage.get("input_tokens")), _int(usage.get("output_tokens")),
                     _int(usage.get("cache_read_input_tokens")), _int(usage.get("cache_creation_input_tokens")))
        served(message.get("model") or event.get("model"))
        return
    response = event.get("response") if isinstance(event.get("response"), dict) else {}
    usage = event.get("usage") if isinstance(event.get("usage"), dict) else response.get("usage")
    if isinstance(usage, dict):
        if "prompt_tokens" in usage or "completion_tokens" in usage:
            details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
            cached = _int(details.get("cached_tokens")) or _int(usage.get("prompt_cache_hit_tokens"))
            keep(max(_int(usage.get("prompt_tokens")) - cached, 0), _int(usage.get("completion_tokens")), cached)
        else:
            details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
            cached, written = _int(details.get("cached_tokens")), _int(details.get("cache_write_tokens"))
            keep(max(_int(usage.get("input_tokens")) - cached - written, 0), _int(usage.get("output_tokens")),
                 cached, written)
    served(event.get("model") or response.get("model"))


def record(provider: str, model_id: str, harness: str, counted: Optional[Counted], *, base: str = "",
           api: str = "openai-completions") -> None:
    """A call in the usage ledger, as the agent's: at the tokens ``counted``
    says, priced as the catalog prices the model; with none said, one call
    whose tokens and cost aren't known."""
    try:
        from openprogram.models.providers.types import AssistantMessage, Model, Usage
        from openprogram.models.usage import usage_scope
        from openprogram.models.usage.recorder import record_failed_request, record_message

        from .conversion import lookup_model
        model_id = model_id or "native"
        try:
            model = lookup_model(f"{provider}/{model_id}")
        except GatewayError:
            model = Model(id=model_id, name=model_id, api=api, provider=provider, base_url=base or "")
        with usage_scope(call_kind="harness", call_label=harness):
            if counted is None or not counted.any():
                record_failed_request(model)
                return
            usage = Usage(input=counted.input, output=counted.output, cache_read=counted.cache_read,
                          cache_write=counted.cache_write, tokens_reported=True)
            record_message(model, AssistantMessage(content=[], api=model.api, provider=provider, model=model.id,
                                                   usage=usage, stop_reason="stop",
                                                   timestamp=int(time.time() * 1000)))
    except Exception:  # noqa: BLE001 - the ledger is best effort
        return


# The request

@dataclass
class Reply:
    """The vendor's answer, its body still coming."""

    status: int
    headers: dict[str, str]
    body: AsyncIterator[bytes]

    async def aclose(self) -> None:
        close = getattr(self.body, "aclose", None)
        if callable(close):
            await close()


def client_options(timeout: float) -> dict[str, Any]:
    """What puts a managed client for a vendor on the process's provider connections."""
    import httpx

    from openprogram.models.providers.http_transport.http_client import connection_options
    return {"timeout": httpx.Timeout(timeout, connect=30.0), "overall_timeout": timeout, **connection_options()}


def _client(url: str):
    from openprogram.host.security.safe_http import configured_safe_async_client
    return configured_safe_async_client(CONSUMER, url, **client_options(TIMEOUT))


async def _send(provider: str, method: str, url: str, headers: dict[str, str], body: bytes,
                tap: Optional[UsageSniffer] = None, on_end=None) -> Reply:
    """``method url`` sent; the answer streams back, read by ``tap`` on its
    way, ``on_end`` called with the status once it has all come."""
    import httpx
    client = _client(url)
    try:
        request = client.build_request(method, url, headers=headers, content=body or None)
        response = await client.send(request, stream=True)
    except httpx.TimeoutException as exc:
        await client.aclose()
        raise GatewayError(504, "api_error", f"{provider} didn't answer in {int(TIMEOUT)} s") from exc
    except httpx.HTTPError as exc:
        await client.aclose()
        raise GatewayError(502, "api_error", f"{provider} didn't answer: {exc}") from exc
    except BaseException:
        await client.aclose()
        raise
    if tap is not None:
        tap = UsageSniffer.for_answer(tap.protocol, response.headers.get("content-type", ""))

    async def chunks() -> AsyncIterator[bytes]:
        try:
            async with contextlib.aclosing(response.aiter_bytes()) as byte_stream:
                async for chunk in byte_stream:
                    if tap is not None:
                        tap.write(chunk)
                    yield chunk
        except Exception as exc:  # noqa: BLE001 - the vendor gone: the answer ends where it is
            _log.info("%s's answer on the native route ended early: %s", provider, type(exc).__name__)
        finally:
            try:
                await response.aclose()
            finally:
                await client.aclose()
                if on_end is not None:
                    on_end(response.status_code, tap)
    out = {k.lower(): v for k, v in response.headers.items() if k.lower() not in ANSWER_DROPPED}
    return Reply(response.status_code, out, chunks())


async def serve(method: str, provider: str, raw_rest: str, query: str, headers: Mapping[str, str], body: bytes,
                *, harness: str) -> Reply:
    """``<method> /v1/openprogram/native/<provider>/<raw_rest>`` (magpie
    ``native``): ``raw_rest`` is the path after the provider as the caller
    escaped it, ``query`` the raw query."""
    import asyncio

    from . import media
    method = method.upper()
    if method not in METHODS:
        raise GatewayError(405, "invalid_request", "the native route takes GET, POST, PUT, PATCH and DELETE")
    if len(body or b"") > MAX_BODY:
        raise GatewayError(413, "invalid_request", f"a request is at most {MAX_BODY >> 20} MiB")
    providers = await asyncio.to_thread(media._providers)
    if provider not in providers:
        raise GatewayError(404, "not_found", f"OpenProgram has no provider {provider!r} turned on")
    key = await asyncio.to_thread(keyed, provider)
    if not key:
        raise GatewayError(403, "permission",
                           f"{provider} isn't reached with an API key, so its own API isn't passed on: the native "
                           "route serves a provider added with a key (a vendor's or your own), never a sign-in's "
                           "account or another OpenProgram")
    base = media.native_base(provider)
    api = media._api(provider)
    rest = raw_rest
    if media.vendor(provider) == "ark" and ark_path(method, unquote(rest)):
        return await _ark(method, provider, base, unquote(rest), query, headers, body, key, harness)
    url = target(base, rest, query_without_key(query))
    if method == "GET":
        body = b""
    model_id = _body_model(body)
    if model_id and await asyncio.to_thread(_model_off, provider, model_id):
        raise GatewayError(403, "permission", f"{provider}/{model_id} is disabled in OpenProgram")
    body, headers, vault = await _masked(body, headers, harness, urlparse(url).path)
    sent = {k: v for k, v in headers.items() if not header_dropped(k)}
    sent = signed(api, key, sent)
    tap = UsageSniffer(sniffed(api, urlparse(url).path), False)

    def ended(status: int, read: Optional[UsageSniffer]) -> None:
        if status >= 400:
            return
        counted = read.usage() if read is not None else None
        record(provider, model_id or (counted.served if counted else ""), harness, counted, base=base, api=api)
    return _unmasked(await _send(provider, method, url, sent, body, tap, ended), vault)


async def _masked(body: bytes, headers: Mapping[str, str], harness: str, path: str) -> tuple[bytes, Mapping[str, str], Any]:
    """A JSON body with its secrets as placeholders, its headers and what the
    answer is restored with (``masking.py``); any other body as it came."""
    from openprogram.models.providers.request_hygiene.raw_requests import protocol_of

    from .masking import masked_bytes
    return await masked_bytes(body, headers, harness, note=protocol_of(path))


def _unmasked(reply: Reply, vault: Any) -> Reply:
    """The vendor's answer to a masked body, with the real values."""
    if vault is None:
        return reply
    from .masking import restored_bytes
    headers = {k: v for k, v in reply.headers.items() if k != "content-length"}
    return Reply(reply.status, headers, restored_bytes(reply.body, reply.headers.get("content-type", ""), vault))


async def _ark(method: str, provider: str, base: str, path: str, query: str, headers: Mapping[str, str],
               body: bytes, key: str, harness: str) -> Reply:
    """Ark's images and video tasks at their short paths, joined to the key's
    base (``/api/v3``), as the route first served them (magpie ``nativeArk``)."""
    import asyncio
    model_id = ""
    sent_body = b""
    if method == "POST":
        try:
            data = json.loads(body or b"null")
        except ValueError as exc:
            raise GatewayError(400, "invalid_request", f"the request isn't JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise GatewayError(400, "invalid_request", "the request is a JSON object, as Ark takes")
        model_id = data.get("model") if isinstance(data.get("model"), str) else ""
        if model_id and await asyncio.to_thread(_model_off, provider, model_id):
            raise GatewayError(403, "permission", f"{provider}/{model_id} is disabled in OpenProgram")
        sent_body = body
    sent_body, _, vault = await _masked(sent_body, {}, harness, "")
    url = base.rstrip("/") + "/" + path + ("?" + query if query else "")
    sent = {"Content-Type": "application/json"} if sent_body else {}
    accept = next((v for k, v in headers.items() if k.lower() == "accept"), "")
    if accept:
        sent["Accept"] = accept
    sent = signed("openai-completions", key, sent)

    def ended(status: int, _read: Optional[UsageSniffer]) -> None:
        if status < 400:
            record(provider, model_id, harness, None, base=base)
    reply = await _send(provider, method, url, sent, sent_body, None, ended)
    # Ark's answer: its type, caching and request id
    kept = {k: v for k, v in reply.headers.items() if k in ("content-type", "cache-control", "x-request-id")}
    return _unmasked(Reply(reply.status, kept, reply.body), vault)


def raw_rest(raw_path: str, provider: str) -> str:
    """The path after ``…/openprogram/native/<provider>/`` in a request's
    raw (still escaped) path, ``""`` when it has none."""
    marker = "/openprogram/native/"
    at = raw_path.find(marker)
    if at < 0:
        return ""
    after = raw_path[at + len(marker):]
    _, slash, rest = after.partition("/")
    return rest if slash else ""
