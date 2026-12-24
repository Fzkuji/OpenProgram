"""Codex beside its ChatGPT sign-in: OpenProgram's models join ChatGPT's.

After yetone/magpie ``internal/gateway/codex_backend.go`` (``CodexPath``,
``codexBackend``, ``codexModels``, ``codexMerged``), ``codex_relay.go``,
``codex_desktop.go`` (``CodexDesktopCatalog``) and ``responses_ws.go`` (MIT
License, Copyright (c) yetone).

Signed in to ChatGPT, Codex can keep its built-in OpenAI provider and its
sign-in and reach the gateway by ``openai_base_url`` alone
(``agents/codex.py``, the Sign-in field's default, magpie's Join). Codex
then sends the gateway what it would send the ChatGPT backend, at
:data:`PATH` under the agent's own path key
(``/gateway/agent/<id>.<mac>/backend-api/codex``, which lets it in whatever
bearer it sends, ``owner_auth``):

* a turn (``/responses``, ``/responses/compact``, the Responses WebSocket)
  for one of OpenProgram's models (a ``provider/model`` id) is served as any
  other gateway turn;
* a turn for one of ChatGPT's own models goes on to OpenAI's backend
  (:data:`CODEX_BASE`) as Codex sent it but for the secrets request
  redaction hides (:func:`relay_masked`, :func:`relay_turn`), on the
  account Codex is signed in to, or, that one spent, the next of its
  accounts in turn with room (``codex_accounts.turn_order``), with that
  account's access token in place of what it carried; one the backend turns
  away for the account goes on to the next, and what each reply says of the
  account's allowance is kept;
* the model list (``/models``) is the backend's for that account with
  OpenProgram's models after it (:func:`merged`), and the Codex app's
  picker, which reads a file, is given the same list as
  ``openprogram-desktop-models.json`` (:func:`desk_text`).

A ChatGPT token goes to OpenAI alone: a turn to ``https://chatgpt.com``,
over OpenProgram's managed client frozen to that origin, never following a
redirect; a refresh to ``auth.openai.com`` (``codex_logins.sign``). It is
never logged. Nothing the gateway holds of its own (its keys, OpenProgram's
provider keys) goes to OpenAI by this route.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Mapping, Optional

_log = logging.getLogger(__name__)

ORIGIN = "https://chatgpt.com"
#: Where Codex signed in to ChatGPT sends its turns (magpie ``provider.CodexBase``).
CODEX_BASE = ORIGIN + "/backend-api/codex"
#: The account's allowance as Codex's /status reads it.
USAGE_URL = ORIGIN + "/backend-api/wham/usage"
#: Where Codex's built-in OpenAI provider reaches the gateway; ending in
#: ``/backend-api/codex`` keeps Codex treating it as that backend (magpie ``CodexPath``).
PATH = "/backend-api/codex"
#: The Codex app's list beside its sign-in (magpie ``magpie-desktop-models.json``).
DESK_NAME = "openprogram-desktop-models.json"
#: How long the backend's list for one account is kept (magpie ``codexListFor``).
LIST_FOR = 300.0
#: How long the gateway waits on the backend's list before answering without it.
LIST_WAIT = 8.0

_CONSUMER = "provider.configured_api"

#: Request headers that never go on: the hop's own, the caller's credentials
#: (the account's sign-in is put in their place), and a page's.
_DROP_IN = frozenset({
    "host", "authorization", "chatgpt-account-id", "content-length", "connection", "keep-alive",
    "transfer-encoding", "upgrade", "te", "trailer", "proxy-authorization", "proxy-connection", "cookie",
    "x-api-key", "x-goog-api-key", "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-real-ip", "origin", "referer", "accept-encoding", "sec-websocket-key", "sec-websocket-version",
    "sec-websocket-extensions", "sec-websocket-protocol",
})
#: Response headers that never come back: the body is handed on decoded.
_DROP_OUT = frozenset({"content-length", "content-encoding", "transfer-encoding", "connection", "keep-alive",
                       "set-cookie", "alt-svc", "strict-transport-security"})


@dataclass(frozen=True)
class SignIn:
    """A ChatGPT sign-in a request goes out on: its access token, its
    ChatGPT account, and which of Codex's accounts it is (``codex_logins``)."""

    token: str = field(repr=False)
    account: str = ""
    key: str = ""


def _codex_home() -> Path:
    from .app import codex_home
    return codex_home()


def signin(home: Optional[Path] = None) -> Optional[SignIn]:
    """The access token and ChatGPT account Codex is signed in to under
    ``home``, from its ``auth.json`` (``codex_store``); ``None`` for no
    ChatGPT sign-in, one kept elsewhere, or an API key forced by its config."""
    import tomllib
    from . import logins as codex_logins, store as codex_store
    home = home or _codex_home()
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        doc = {}
    except (OSError, ValueError):
        return None
    if str(doc.get("forced_login_method") or "").strip().lower() == "api":
        return None
    auth, _ = codex_store.known(home)
    found = codex_logins.of_auth(auth) if auth is not None else None
    if found is None:
        return None
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    return SignIn(str(tokens.get("access_token")), found.account, found.key)


def sent_signin(headers: Mapping[str, str]) -> Optional[SignIn]:
    """The ChatGPT sign-in Codex sent with a request, for a Codex that keeps it where
    it isn't read (``codex_store.kept_elsewhere``): its turns go on as it sent them. ``None``
    where Codex's sign-in is in its file, and for a bearer that isn't a ChatGPT
    access token (the gateway's key, an API key), which never goes to OpenAI."""
    from . import projects, store as codex_store
    if not codex_store.kept_elsewhere(_codex_home()):
        return None
    sent = {k.lower(): v for k, v in headers.items()}
    kind, _, token = sent.get("authorization", "").partition(" ")
    if kind.lower() != "bearer" or "https://api.openai.com/auth" not in projects._claims(token):
        return None
    return SignIn(token, sent.get("chatgpt-account-id", "") or
                  projects.identity_of({"tokens": {"id_token": token}})[1])


def join_url(worker: str, key: str) -> str:
    """Codex's ``openai_base_url`` beside its sign-in: :data:`PATH` under the
    agent's path key."""
    from ..keys import path_key
    return f"{worker}/gateway/agent/{path_key(key)}{PATH}"


def is_join_url(value: Any) -> bool:
    """``value`` is a base URL :func:`join_url` made (this OpenProgram's or another's)."""
    text = str(value or "").rstrip("/")
    return "/gateway/agent/" in text and text.endswith(PATH)


def ours(model: Any) -> bool:
    """A model Codex names that OpenProgram serves: a ``provider/model`` id
    (Codex's own are bare slugs)."""
    return isinstance(model, str) and "/" in model.strip("/")


def upstream_headers(incoming: Mapping[str, str], sign: SignIn) -> dict[str, str]:
    """What Codex sent, but the hop's and its credentials, with ``sign`` in their place."""
    out = {k: v for k, v in incoming.items() if k.lower() not in _DROP_IN}
    out["Authorization"] = f"Bearer {sign.token}"
    if sign.account:
        out["chatgpt-account-id"] = sign.account
    return out


def client_headers(version: str = "") -> dict[str, str]:
    """What Codex itself sends the backend beside its sign-in, for a request
    OpenProgram makes on its behalf (its list, its allowance)."""
    out = {"originator": "codex_cli_rs", "User-Agent": f"codex_cli_rs/{version or '0.0.0'}"}
    if version:
        out["version"] = version
    return out


def downstream_headers(upstream: Mapping[str, str]) -> dict[str, str]:
    """The backend's reply headers Codex reads (its rate limits, the models'
    ETag, the turn state), less the hop's and its cookies; names in lower case."""
    return {k.lower(): v for k, v in upstream.items() if k.lower() not in _DROP_OUT}


# Clients frozen to OpenAI's ChatGPT origin (module hooks, so tests can fake the backend)

def _owner_exception():
    from openprogram.host.security.url_policy import OwnerURLException
    return OwnerURLException(consumer=_CONSUMER, origin=ORIGIN)


def _async_client():
    from openprogram.models.providers.http_transport.http_client import build_async_client
    return build_async_client(consumer=_CONSUMER, configured_origin=ORIGIN, owner_exception=_owner_exception())


def _client():
    from openprogram.host.security import safe_http
    return safe_http.configured_safe_client(_CONSUMER, ORIGIN, owner_exception=_owner_exception(), timeout=15)


def _url(rest: str, query: str = "") -> str:
    url = CODEX_BASE + "/" + rest.lstrip("/")
    return url + ("?" + query if query else "")


@dataclass
class Upstream:
    """A reply of OpenAI's backend, its body still coming."""

    status: int
    headers: dict[str, str]
    body: AsyncIterator[bytes]


async def relay(method: str, rest: str, query: str, headers: Mapping[str, str], body: bytes,
                sign: SignIn) -> Upstream:
    """Send Codex's request on to OpenAI's backend as it came (``rest`` under
    :data:`CODEX_BASE`), on Codex's own sign-in; the reply streams back."""
    client = _async_client()
    request = client.build_request(method, _url(rest, query), headers=upstream_headers(headers, sign),
                                   content=body or None)
    try:
        response = await client.send(request, stream=True, follow_redirects=False)
    except BaseException:
        await client.aclose()
        raise

    async def chunks() -> AsyncIterator[bytes]:
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
        finally:
            await response.aclose()
            await client.aclose()
    return Upstream(response.status_code, downstream_headers(response.headers), chunks())


def _buffered(data: bytes) -> AsyncIterator[bytes]:
    async def once() -> AsyncIterator[bytes]:
        yield data
    return once()


def _turn_of(headers: Mapping[str, str], body: bytes) -> tuple[str, bool]:
    """The model a turn asks for, and whether it starts on a message of the
    user's (In turn moves on there) rather than going on after a tool call."""
    try:
        encoding = next((v for k, v in headers.items() if k.lower() == "content-encoding"), "")
        from ..masking import decoded
        data = json.loads(decoded(body, encoding) or b"{}")
    except Exception:  # noqa: BLE001 - not read: no model, a turn of its own
        return "", True
    if not isinstance(data, dict):
        return "", True
    items = data.get("input") if isinstance(data.get("input"), list) else []
    last = items[-1] if items and isinstance(items[-1], dict) else {}
    new_turn = not items or (last.get("role") == "user" and last.get("type", "message") == "message")
    return str(data.get("model") or ""), new_turn


async def relay_masked(method: str, rest: str, query: str, headers: Mapping[str, str], body: bytes,
                       sign: Optional[SignIn] = None) -> Upstream:
    """A request passed on with its keys, tokens and passwords as placeholders
    and the reply with the real values (``masking.py``), as Codex sent it when
    there are none or request redaction is off: a turn on Codex's accounts in
    turn (:func:`relay_turn`), any other request on ``sign``."""
    from ..masking import masked_bytes, restored_bytes
    path = "/" + rest.strip("/")
    body, headers, vault = await masked_bytes(body, headers, "codex", note="responses" if path == "/responses" else "",
                                              keep=path == "/responses/compact")
    upstream = await (relay_turn(method, rest, query, headers, body) if sign is None
                      else relay(method, rest, query, headers, body, sign))
    if vault is None:
        return upstream
    kind = next((value for name, value in upstream.headers.items() if name.lower() == "content-type"), "")
    kept = {name: value for name, value in upstream.headers.items() if name.lower() != "content-length"}
    return Upstream(upstream.status, kept, restored_bytes(upstream.body, kind, vault))


async def relay_turn(method: str, rest: str, query: str, headers: Mapping[str, str], body: bytes) -> Upstream:
    """A turn on one of ChatGPT's own models passed on to OpenAI's backend
    (magpie ``codexUpstreamOn`` through ``codexAccounts``): on each of
    Codex's accounts in turn (``codex_accounts.turn_order``) till one takes
    it, a token the backend calls expired renewed once; one turned away for
    the account is marked out and the next tried, the last refusal handed
    back as it came. What the reply says of the account is kept. One of a
    Codex that keeps its sign-in where it isn't read goes on as it came
    (:func:`sent_signin`). Raises
    :class:`~.conversion.GatewayError` when Codex is on no ChatGPT account."""
    from . import accounts as codex_accounts, logins as codex_logins
    from ..conversion import GatewayError
    sent = await asyncio.to_thread(sent_signin, headers)
    if sent is not None:  # whose it is isn't known: on the account Codex is on, and no other
        return await relay(method, rest, query, headers, body, sent)
    model, new_turn = _turn_of(headers, body)
    order = await asyncio.to_thread(codex_accounts.turn_order, None, model, new_turn)
    if not order:
        if await asyncio.to_thread(codex_logins.live) is not None:
            raise GatewayError(429, "usage_limit_reached",
                               "every one of Codex's ChatGPT accounts is at its usage cap till a window renews")
        raise GatewayError(401, "unauthorized", "Codex isn't signed in to ChatGPT")
    last: Optional[Upstream] = None
    for key in order:
        try:
            token, account = await asyncio.to_thread(codex_logins.sign, key)
        except Exception as exc:  # noqa: BLE001 - this account can't be used now: the next
            _log.info("a Codex account passed over for a turn: %s", type(exc).__name__)
            continue
        started = time.monotonic()
        upstream = await relay(method, rest, query, headers, body, SignIn(token, account, key))
        if upstream.status == 401:
            data = b"".join([chunk async for chunk in upstream.body])
            try:
                token, account = await asyncio.to_thread(codex_logins.sign, key, token)
            except Exception:  # noqa: BLE001 - not renewed: Codex is told as the backend said
                last = Upstream(upstream.status, upstream.headers, _buffered(data))
                continue
            upstream = await relay(method, rest, query, headers, body, SignIn(token, account, key))
        codex_accounts.heard(key, upstream.headers)
        if upstream.status >= 400:
            data = b"".join([chunk async for chunk in upstream.body])
            if codex_accounts.account_out(upstream.status, data):
                codex_accounts.note_out(key)
                last = Upstream(upstream.status, upstream.headers, _buffered(data))
                continue
            return Upstream(upstream.status, upstream.headers, _buffered(data))
        return Upstream(upstream.status, upstream.headers, codex_accounts.tapped(key, upstream.body, model, started))
    if last is None:
        raise GatewayError(401, "unauthorized", "none of Codex's ChatGPT accounts can be used now; sign in again")
    return last


# The model list (magpie codexModels, codexMerged, CodexDesktopCatalog)

_lists_lock = threading.Lock()
_lists: dict[str, tuple[float, list[Any], str]] = {}


def _kept_list(account: str) -> Optional[tuple[list[Any], str]]:
    with _lists_lock:
        hit = _lists.get(account)
    if hit and time.monotonic() - hit[0] < LIST_FOR:
        return hit[1], hit[2]
    return None


def _keep_list(account: str, models: list[Any], etag: str) -> None:
    with _lists_lock:
        _lists[account] = (time.monotonic(), models, etag)


def forget_lists() -> None:
    with _lists_lock:
        _lists.clear()


def _models_of(text: bytes) -> Optional[list[Any]]:
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    models = doc.get("models") if isinstance(doc, dict) else None
    return [m for m in models if isinstance(m, dict)] if isinstance(models, list) else None


async def backend_list(sign: SignIn, query: str, headers: Mapping[str, str]
                       ) -> tuple[Optional[list[Any]], str, Optional[tuple[int, bytes, str]]]:
    """The backend's list for the account: its models, its ETag, and a
    refusal to hand Codex as it came (a sign-in to renew), each kept
    :data:`LIST_FOR`; ``(None, "", None)`` when it didn't answer."""
    kept = _kept_list(sign.account)
    if kept is not None:
        return kept[0], kept[1], None
    want = {k: v for k, v in headers.items() if k.lower() not in ("if-none-match", "if-modified-since")}
    try:
        reply = await asyncio.wait_for(relay("GET", "/models", query, want, b"", sign), LIST_WAIT)
        data = b"".join([chunk async for chunk in reply.body])
    except Exception as exc:  # noqa: BLE001 - not reached: Codex's last list stands in
        _log.info("the ChatGPT backend's model list not read: %s", type(exc).__name__)
        return None, "", None
    if reply.status in (401, 403):
        return None, "", (reply.status, data, reply.headers.get("content-type", "application/json"))
    models = _models_of(data) if reply.status < 300 else None
    if models is None:
        return None, "", None
    etag = next((v for k, v in reply.headers.items() if k.lower() == "etag"), "")
    _keep_list(sign.account, models, etag)
    return models, etag, None


def backend_list_now(sign: SignIn, version: str = "") -> Optional[list[Any]]:
    """The backend's list for the account, asked from a thread that isn't the
    server's (a connect, a sync); ``None`` when it didn't answer."""
    kept = _kept_list(sign.account)
    if kept is not None:
        return kept[0]
    try:
        with _client() as client:
            reply = client.get(_url("/models", f"client_version={version}" if version else ""),
                               headers=upstream_headers(client_headers(version), sign), follow_redirects=False)
    except Exception as exc:  # noqa: BLE001 - not reached: Codex's last list stands in
        _log.info("the ChatGPT backend's model list not read: %s", type(exc).__name__)
        return None
    models = _models_of(reply.content) if reply.status_code < 300 else None
    if models is not None:
        _keep_list(sign.account, models, reply.headers.get("etag", ""))
    return models


def ours_entries(rows: list[dict[str, Any]], versions: list[str], home: Path, chosen: str = "") -> list[dict[str, Any]]:
    """OpenProgram's models as Codex's list entries (``codex_app.catalog_text``)."""
    from .app import catalog_text
    text = catalog_text(chosen, versions, rows, home=home)
    return _models_of(text.encode("utf-8")) or [] if text else []


def merged(own: list[Any], extra: list[dict[str, Any]]) -> list[Any]:
    """The list Codex is handed beside its sign-in: ChatGPT's own as the
    backend listed them, OpenProgram's after them (a slug ChatGPT's list
    has stays ChatGPT's), placed after the last of ChatGPT's by priority
    (magpie ``codexMerged``)."""
    slugs = {m.get("slug") for m in own if isinstance(m, dict)}
    top = max((m.get("priority") for m in own if isinstance(m, dict) and isinstance(m.get("priority"), int)),
              default=0)
    out = list(own)
    for entry in extra:
        if entry.get("slug") in slugs:
            continue
        out.append({**entry, "priority": top + 1 + len(out) - len(own)})
    return out


def desk_text(chosen: str, versions: list[str], rows: list[dict[str, Any]], home: Path) -> Optional[str]:
    """The list the Codex app's picker reads beside its sign-in, as
    ``model_catalog_json`` names it: the backend's list for the account (else
    Codex's last, its ``models_cache.json``), OpenProgram's after it. With
    neither, ``None``: the file stays as it was rather than hold
    OpenProgram's alone (magpie ``CodexDesktopCatalog``)."""
    from .app import cache_entries
    sign = signin(home)
    own = backend_list_now(sign, versions[0] if versions else "") if sign else None
    if own is None:
        own = list(cache_entries(home).values())
    if not own:
        return None
    return json.dumps({"models": merged(own, ours_entries(rows, versions, home, chosen))}, indent=1)


def desk_path(home: Path) -> Path:
    return home / DESK_NAME
