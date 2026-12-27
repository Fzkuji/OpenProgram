"""OpenAI's Realtime API over a WebSocket: ``GET /v1/realtime?model=…`` upgraded.

After yetone/magpie ``internal/gateway/realtime.go`` (``realtime``,
``sameOriginSocket``, ``realtimeSubprotocols``, ``resolveRealtimeModel``,
``dashScopeBase``, ``realtimeURL``, ``dialRealtime``, ``audioFrame``,
``realtimeSession.pipe``, ``copy``, ``heard``, ``trimReason``) (MIT License,
Copyright (c) yetone).

A realtime session goes to one model's provider, at its Realtime address,
with OpenProgram's own API key for it, and is passed on frame by frame both
ways. OpenAI's Realtime API and DashScope's (Qwen's) realtime models take
it: a provider's realtime address is its OpenAI-style base's, DashScope's
(``…/compatible-mode/v1``) at ``/api-ws/v1/realtime`` on the same host (a
Qwen Token Plan's realtime voice, ``qwen-audio-3.0-realtime-plus``, at the
plan's own host), any other at base + ``/realtime`` (OpenAI's
``/v1/realtime``, another OpenProgram's gateway's), the model in its query.

The model is ``provider/model``; a bare id is the one enabled model by that
id, else the one DashScope provider turned on (a Token Plan's host lists no
models). A model turned off in OpenProgram is refused 403. A page of another
origin can't open a session (a browser's WebSocket isn't held by CORS): the
upgrade has no ``Origin``, or one at the address it was sent to. The
subprotocols the client offers go on, less the ones a browser carries an
OpenAI key, organization or project in; the caller's own credentials never
do. ``OpenAI-Beta`` goes on, as OpenAI's beta Realtime API asks for it.

Frames are read only to count each ``response.done``'s usage, recorded in
the usage ledger as the agent's (the cached input tokens apart), and keep
the last ``error``'s message; a frame of base64 audio alone isn't read.
When one side ends, the other is closed with the same code; a vendor that
drops the session closes the client's with 1011 and why.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .conversion import REF_PREFIX, GatewayError

_log = logging.getLogger(__name__)

#: How long the vendor may take to open the session (magpie ``realtimeDial``).
DIAL_SECONDS = 30.0
#: The largest frame read either way (magpie ``realtimeReadLimit``): a few
#: seconds of base64 audio is well under it.
READ_LIMIT = 32 << 20
#: Close codes that say a connection ended with no close frame.
_ABNORMAL = (None, 1005, 1006, 1015)
#: Subprotocols a browser carries OpenAI's credentials in, never passed on.
_CREDENTIAL_SUBPROTOCOLS = ("openai-insecure-api-key.", "openai-organization.", "openai-project.")


class Closed(Exception):
    """A side of the session closed: its code (``None`` for none said) and reason."""

    def __init__(self, code: Optional[int], reason: str = "") -> None:
        super().__init__(f"{code} {reason}".strip())
        self.code = code
        self.reason = reason


class Refused(Exception):
    """The vendor didn't open the session: the status to answer and why."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Upstream(Protocol):
    """The vendor's end of a session."""

    subprotocol: Optional[str]

    async def send(self, data: str | bytes) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self, code: int, reason: str) -> None: ...


# The model and its address

def same_origin(headers: Any) -> bool:
    """The upgrade has no Origin (a program's client), or one at the address
    it was sent to (magpie ``sameOriginSocket``)."""
    origin = headers.get("origin") or ""
    if not origin:
        return True
    parsed = urlparse(origin)
    return bool(parsed.netloc) and parsed.netloc.lower() == (headers.get("host") or "").lower()


def subprotocols(headers: Any) -> list[str]:
    """The subprotocols the client offered, less the ones a browser carries
    an OpenAI key, organization or project in (magpie ``realtimeSubprotocols``)."""
    values = headers.getlist("sec-websocket-protocol") if hasattr(headers, "getlist") \
        else [headers.get("sec-websocket-protocol") or ""]
    out = []
    for value in values:
        for item in (value or "").split(","):
            item = item.strip()
            if item and not item.startswith(_CREDENTIAL_SUBPROTOCOLS):
                out.append(item)
    return out


def dashscope_base(base: str) -> bool:
    """DashScope's OpenAI-compatible base (magpie ``dashScopeBase``)."""
    return base.rstrip("/").endswith("/compatible-mode/v1")


def resolve(asked: str) -> tuple[str, str]:
    """``(provider, model id)`` a session goes to (magpie
    ``resolveRealtimeModel``): ``provider/model`` of a provider turned on; a
    bare id the one enabled model by that id, else the one DashScope
    provider turned on. 404 for none, or for one more than one may serve."""
    from . import media
    from .conversion import enabled_model_refs
    model = asked.strip().removeprefix(REF_PREFIX)
    providers = media._providers()
    pid, slash, rest = model.partition("/")
    if slash and rest and pid in providers:
        return pid, rest
    if slash:
        raise GatewayError(404, "not_found", f"OpenProgram knows no model {model!r}: name it provider/model, "
                                             "of a provider turned on")
    hits = [row["id"] for row in enabled_model_refs() if str(row.get("id") or "").endswith("/" + model)]
    if len(hits) == 1:
        provider, _, model_id = hits[0].partition("/")
        return provider, model_id
    found = [p for p in providers if dashscope_base(media.openai_base(p))]
    if len(found) == 1:
        return found[0], model
    if not found and not hits:
        raise GatewayError(404, "not_found", f"OpenProgram knows no model {model!r}: name it provider/model")
    names = hits or [f"{p}/{model}" for p in found]
    raise GatewayError(404, "not_found", f"more than one provider may serve {model}: name one, as "
                       + " or ".join(names))


def url_of(provider: str, model_id: str) -> str:
    """Where ``provider`` takes a realtime session for ``model_id`` (magpie
    ``realtimeURL``); 400 for one with no OpenAI-style API."""
    from . import media
    base = media.openai_base(provider).rstrip("/")
    if not base:
        raise GatewayError(400, "invalid_request", f"{provider} has no OpenAI-style API, so no Realtime API")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GatewayError(400, "invalid_request", f"{provider}'s address isn't one a WebSocket is opened at")
    path = parsed.path.rstrip("/")
    if dashscope_base(base):
        path = path.removesuffix("/compatible-mode/v1") + "/api-ws/v1/realtime"
    else:
        path += "/realtime"
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "model"]
    query.append(("model", model_id))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, path, "", urlencode(query), ""))


def headers_for(provider: str, key: str, beta: str) -> dict[str, str]:
    """The handshake's headers: the key as the provider takes it, and
    ``OpenAI-Beta`` as the caller sent it."""
    from . import media
    headers = {"api-key": key} if media._api(provider).startswith("azure-") else (
        {"Authorization": f"Bearer {key}"} if key else {})
    if beta:
        headers["OpenAI-Beta"] = beta
    return headers


def trim_reason(text: str) -> str:
    """A close frame's reason, 123 bytes at most (magpie ``trimReason``)."""
    data = text.encode("utf-8")
    if len(data) <= 123:
        return text
    return data[:120].decode("utf-8", "ignore")[:-1] + "…"


def audio_frame(kind: str) -> bool:
    """A frame that carries base64 audio and nothing else (magpie ``audioFrame``)."""
    return kind == "input_audio_buffer.append" or kind.endswith("audio.delta")


# The vendor's end

class _Socket:
    """A websockets client connection as an :class:`Upstream`."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.subprotocol = connection.subprotocol

    async def send(self, data: str | bytes) -> None:
        from websockets.exceptions import ConnectionClosed
        try:
            await self._connection.send(data)
        except ConnectionClosed as exc:
            raise _closed(exc) from exc

    async def recv(self) -> str | bytes:
        from websockets.exceptions import ConnectionClosed
        try:
            return await self._connection.recv()
        except ConnectionClosed as exc:
            raise _closed(exc) from exc

    async def close(self, code: int, reason: str) -> None:
        try:
            await self._connection.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001 - gone already
            return


def _closed(exc: Any) -> Closed:
    frame = getattr(exc, "rcvd", None)
    return Closed(getattr(frame, "code", None), getattr(frame, "reason", "") or "")


async def dial(url: str, headers: dict[str, str], offered: list[str], *,
               compression: str | None = "deflate") -> Upstream:
    """Open the session at the vendor (magpie ``dialRealtime``); a refusal's
    status is the vendor's, a handshake that takes too long 504."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus
    from websockets.typing import Subprotocol

    from openprogram.host.security.http_proxy import proxy_for_url
    from openprogram.host.security.websocket_proxy import client_connection
    host = urlparse(url).hostname or url
    try:
        connection = await connect(url, additional_headers=headers, compression=compression,
                                   subprotocols=[Subprotocol(p) for p in offered] or None,
                                   proxy=proxy_for_url(url), open_timeout=DIAL_SECONDS, max_size=READ_LIMIT,
                                   ping_interval=None, user_agent_header=None,
                                   create_connection=client_connection())
    except InvalidStatus as exc:
        status = exc.response.status_code
        body = bytes(exc.response.body or b"")
        from .media import _said
        hint = " — the provider may not serve the Realtime API" if status in (404, 405) else ""
        raise Refused(status, f"{host}: {status}{_said(body)}{hint}") from exc
    except asyncio.TimeoutError as exc:
        raise Refused(504, f"{host} didn't open the session in {int(DIAL_SECONDS)} s") from exc
    except OSError as exc:
        raise Refused(502, f"{host}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - any other failed handshake
        raise Refused(502, f"{host}: {exc}") from exc
    return _Socket(connection)


# The session

@dataclass
class Session:
    """One session's counts, for the usage ledger (magpie ``realtimeSession``)."""

    provider: str
    model: str
    harness: str
    base: str = ""
    last_error: str = ""
    responses: int = 0
    record: Callable[..., None] = field(default=lambda *a, **k: None)

    def heard(self, text: str) -> None:
        """A vendor's event read (magpie ``heard``): a ``response.done``'s
        usage recorded as a call of its own, an error kept."""
        if '"response.done"' not in text and '"error"' not in text:
            return
        try:
            event = json.loads(text)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            self.last_error = str(error.get("message") or "")
        elif kind == "response.done":
            response = event.get("response") if isinstance(event.get("response"), dict) else {}
            usage = response.get("usage")
            if not isinstance(usage, dict):
                return
            from .native import Counted, _int
            tokens_in, tokens_out = _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))
            details = usage.get("input_token_details") or usage.get("input_tokens_details") or {}
            cached = min(_int(details.get("cached_tokens")) if isinstance(details, dict) else 0, tokens_in)
            self.responses += 1
            # the ledger's input leaves out what was read from the cache
            self.record(self.provider, self.model, self.harness,
                        Counted(input=tokens_in - cached, output=tokens_out, cache_read=cached), base=self.base)


class Mask:
    """One session's secrets: placeholders in what the client sends as text,
    the real values in what the vendor answers (``masking.py``). Audio goes
    on as it is, in both directions."""

    def __init__(self, harness: str) -> None:
        from openprogram.models.providers.request_hygiene.redaction import redaction_enabled
        self._harness = harness
        self._on = redaction_enabled()
        self._vault: Any = None
        self._events: Any = None
        self._told = False

    def sent(self, data: str) -> str:
        """A client's frame as it goes to the vendor."""
        if not self._on or '"input_audio_buffer.append"' in data[:200]:
            return data
        from openprogram.models.providers.request_hygiene import raw_requests, redaction
        try:
            frame = json.loads(data)
        except ValueError:
            return data
        if not isinstance(frame, dict) or audio_frame(str(frame.get("type"))):
            return data
        if self._vault is None:
            self._vault = redaction.new_vault(agent=self._harness)
            self._events = raw_requests.Events(self._vault)
        known = len(self._vault.values())
        redaction.collect_secrets(frame, self._vault, "request")
        if len(self._vault.values()) > known:
            redaction.note_hidden(self._vault, frame, agent=self._harness)
        if not self._vault:
            return data
        out = raw_requests.mapped(frame, self._vault.hide)
        if out == frame:
            return data
        if not self._told:
            self._told = _tell_model(out, redaction.NOTE)
        return json.dumps(out, ensure_ascii=False)

    def heard(self, data: str) -> list[str]:
        """The frames the client gets for one of the vendor's."""
        if self._events is None or not self._vault:
            return [data]
        try:
            event = json.loads(data)
        except ValueError:
            return [data]
        if not isinstance(event, dict) or audio_frame(str(event.get("type"))):
            return [data]
        frames = self._events.feed(event)
        return [*(json.dumps(extra, ensure_ascii=False) for extra in frames[:-1]),
                data if frames[-1] == event else json.dumps(frames[-1], ensure_ascii=False)]


def _tell_model(frame: dict[str, Any], note: str) -> bool:
    """Put ``note`` where the frame's placeholder is read: beside the session's
    or the reply's instructions, or in the message or tool result itself."""
    for name in ("session", "response"):
        part = frame.get(name)
        if isinstance(part, dict) and isinstance(part.get("instructions"), str):
            part["instructions"] += f"\n\n{note}"
            return True
    item = frame.get("item")
    if isinstance(item, dict) and isinstance(item.get("output"), str):
        item["output"] += f"\n\n{note}"
        return True
    if isinstance(item, dict) and isinstance(item.get("content"), list) and item.get("role") in ("user", "system"):
        item["content"].append({"type": "input_text", "text": note})
        return True
    return False


Deny = Callable[[int, str], Awaitable[None]]


async def _deny(websocket: Any, status: int, message: str) -> None:
    """The upgrade refused with an HTTP answer in OpenAI's error shape."""
    from fastapi.responses import JSONResponse

    from .responses import error_body
    kind = {400: "invalid_request", 403: "permission", 404: "not_found", 426: "invalid_request",
            429: "rate_limit"}.get(status, "api_error")
    body = error_body(GatewayError(status, kind, message))
    try:
        await websocket.send_denial_response(JSONResponse(body, status_code=status))
    except RuntimeError:
        await websocket.close(code=1008, reason=trim_reason(message))


async def serve(websocket: Any, harness: str, *, dialer: Optional[Callable[..., Awaitable[Upstream]]] = None) -> None:
    """``GET /v1/realtime`` upgraded (magpie ``realtime``): the session
    opened at the model's provider, then passed on both ways till one ends."""
    from . import key_scope, media, native
    if not same_origin(websocket.headers):
        await _deny(websocket, 403, "OpenProgram opens a realtime session only for a client that isn't a web page, "
                                    "or a page at OpenProgram's own address")
        return
    asked = (websocket.query_params.get("model") or "").strip()
    if not asked:
        await _deny(websocket, 400, "name the model: /v1/realtime?model=<provider>/<model> "
                                    "(openai/gpt-realtime, a Qwen Token Plan's qwen-audio-3.0-realtime-plus)")
        return
    try:
        provider, model_id = await asyncio.to_thread(resolve, asked)
        if await asyncio.to_thread(key_scope.key_allows, None, f"{provider}/{model_id}") == key_scope.DISABLED:
            raise GatewayError(403, "permission", f"{provider}/{model_id} is disabled in OpenProgram")
        url = await asyncio.to_thread(url_of, provider, model_id)
        key = await asyncio.to_thread(media._key, provider)
    except GatewayError as error:
        await _deny(websocket, error.status, str(error))
        return
    headers = headers_for(provider, key, websocket.headers.get("openai-beta") or "")
    try:
        up = await (dialer or dial)(url, headers, subprotocols(websocket.headers))
    except Refused as refused:
        # the vendor's own status and message
        await _deny(websocket, refused.status if 400 <= refused.status < 600 else 502, refused.message)
        return
    await websocket.accept(subprotocol=up.subprotocol or None)
    session = Session(provider, model_id, harness, base=media.native_base(provider), record=native.record)
    await pipe(websocket, up, session, urlparse(url).hostname or provider)


async def pipe(websocket: Any, up: Upstream, session: Session, host: str) -> tuple[int, str]:
    """Pass frames both ways until one side ends, then close the other with
    the same code (magpie ``pipe``, ``copy``); the session's status and, for
    one that broke, why."""
    mask = Mask(session.harness)

    async def from_client() -> tuple[bool, Optional[int], str]:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return True, message.get("code"), message.get("reason") or ""
            data = message.get("text") if message.get("text") is not None else message.get("bytes")
            if data is None:
                continue
            try:
                await up.send(mask.sent(data) if isinstance(data, str) else data)
            except Closed as closed:
                return False, closed.code, closed.reason

    async def from_vendor() -> tuple[bool, Optional[int], str]:
        while True:
            try:
                data = await up.recv()
            except Closed as closed:
                return False, closed.code, closed.reason
            try:
                if isinstance(data, str):
                    session.heard(data)
                    for frame in mask.heard(data):
                        await websocket.send_text(frame)
                else:
                    await websocket.send_bytes(data)
            except Exception:  # noqa: BLE001 - the client gone
                return True, None, ""

    tasks = [asyncio.create_task(from_client()), asyncio.create_task(from_vendor())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        for task in tasks:
            task.cancel()
        await up.close(1001, "")
        raise
    for task in pending:
        task.cancel()
    try:
        by_client, code, reason = next(iter(done)).result()
    except Exception as exc:  # noqa: BLE001 - a side that failed is one that broke
        by_client, code, reason = False, None, str(exc)
    status, why = 200, ""
    if code in _ABNORMAL:
        if by_client:
            code, reason = 1001, ""
        else:
            status, why = 502, f"{host} ended the session"
            code, reason = 1011, trim_reason(why)
    elif not by_client and code not in (1000, 1001):
        status, why = 502, f"{host} closed the session {code} {reason}".strip()
    await up.close(code, reason)
    try:
        await websocket.close(code=code, reason=reason)
    except Exception as exc:  # noqa: BLE001 - closed already
        _log.debug("the client's side of a realtime session was closed already: %s", type(exc).__name__)
    if why:
        _log.info("a realtime session to %s ended: %s", session.provider, why)
    return status, why or session.last_error
