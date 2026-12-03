"""How a request to Amazon Bedrock is authenticated, its runtime's and Mantle's.

After yetone/magpie ``internal/provider/bedrock_sigv4.go`` and
``keep_secrets.go`` (MIT License, Copyright (c) yetone):

- A Bedrock API key (``ABSK…``; AWS's own variable is
  ``AWS_BEARER_TOKEN_BEDROCK``) is sent when there is one, and nothing is
  signed (magpie ``SignsWithAccessKey``). A request never carries both a
  key and a SigV4 signature: Bedrock turns such a request away (magpie #176).
- Otherwise an AWS access key signs it with SigV4, for the region and
  service its host names (:func:`bedrock_host_scope`: the runtime's
  ``bedrock``, Mantle's ``bedrock-mantle``), over ``host`` and the
  ``x-amz-*`` headers alone, as magpie's signer does, so a header changed
  after signing never breaks it.
- The session token goes only with the access key it came with: the
  environment's with the environment's key, a profile's with that
  profile's (magpie ``KeepSecrets`` keeps a token with its own key).
- The key is read locally, from the environment or the AWS files'
  profile. An SSO, role or ``credential_process`` profile holds none and is
  refused: AWS's resolvers for those make their own network calls (STS,
  SSO, instance metadata) outside OpenProgram's managed transport. magpie
  takes an access key and its token as typed in and reads no profile.

Mantle (``bedrock-mantle.{region}.api.aws``) speaks OpenAI's and Anthropic's
APIs: Claude on Messages at ``/anthropic``, OpenAI's GPT and xAI's Grok on
Responses at ``/openai/v1``, every other model on chat completions at ``/v1``
(magpie ``MantleBase``, ``bedrock_mantle_test.go``).

A model of a maker that rule does not know yet is asked at the prefix it
guesses, and Mantle answers ``model `x` isn't supported on this route``;
it is asked once more at the other prefix, and, served there, is asked
there from then on, for as long as the process runs (magpie
``internal/gateway/mantle.go``, :func:`mantle_send`).
"""
from __future__ import annotations

import json
import re
import threading
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from openprogram.models.auth.aws_access_key import NoAccessKey, access_key, has_access_key, region

SENTINEL = "<authenticated>"
MANTLE = "amazon-bedrock-mantle"


def bedrock_host_scope(host: str) -> tuple[str, str]:
    """The region and service of a Bedrock host:
    ``bedrock-runtime[-fips].{region}.amazonaws.com[.cn]`` is ``bedrock``,
    ``bedrock-mantle.{region}.api.aws`` is ``bedrock-mantle``; ``("", "")``
    for any other (magpie ``bedrockHostScope``)."""
    host = (host or "").lower()
    if host.startswith("["):
        return "", ""
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    labels = host.split(".")
    if len(labels) < 4:
        return "", ""
    rest = ".".join(labels[2:])
    if labels[0] in ("bedrock-runtime", "bedrock-runtime-fips") and rest in ("amazonaws.com", "amazonaws.com.cn"):
        return labels[1], "bedrock"
    if labels[0] == "bedrock-mantle" and rest == "api.aws":
        return labels[1], "bedrock-mantle"
    return "", ""


def aws_scope(host: str, bases: tuple[str, ...] = (), mantle: bool = False) -> tuple[str, str]:
    """The region and service a request to ``host`` is signed for: from
    Bedrock's own host, or, for one in front of it (a proxy, a test's
    server), from the provider's ``bases``; us-east-1 when none names one
    (magpie ``awsScope``)."""
    region, service = bedrock_host_scope(host)
    if region:
        return region, service
    service = "bedrock-mantle" if mantle else "bedrock"
    for base in bases:
        found, _ = bedrock_host_scope(urlsplit(base).netloc)
        if found:
            return found, service
    return "us-east-1", service


def key_of(api_key: Any) -> str:
    """A Bedrock API key from the credential a request was handed: ``""``
    for none or the access-key sentinel."""
    value = str(api_key or "").strip()
    return "" if not value or value == SENTINEL else value


def signed(method: str, url: str, body: bytes, keys: dict[str, str], region_name: str, service: str,
           amz: dict[str, str] | None = None) -> dict[str, str]:
    """The headers that sign a request with SigV4 as botocore signs it, over
    ``host`` and the ``x-amz-*`` headers (``amz``, ``X-Amz-Date`` and the
    session token) alone: ``Authorization``, ``X-Amz-Date``, and
    ``X-Amz-Security-Token`` with a temporary key."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    request = AWSRequest(method=method, url=url, data=body or b"", headers=dict(amz or {}))
    credentials = Credentials(keys["aws_access_key_id"], keys["aws_secret_access_key"],
                              keys.get("aws_session_token") or None)
    SigV4Auth(credentials, service, region_name).add_auth(request)
    return {name: request.headers[name] for name in ("Authorization", "X-Amz-Date", "X-Amz-Security-Token")
            if name in request.headers}


_KEY_HEADERS = ("authorization", "x-api-key")
_SIGNATURE_HEADERS = ("authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256")


async def sign_request(request: Any) -> None:
    """An httpx request hook for a client at a Bedrock host: a request
    handed the access-key sentinel in place of a key (Mantle with an access
    key alone) is signed with SigV4 and carries no key; one with a Bedrock
    API key carries the key and no signature."""
    region_name, service = bedrock_host_scope(request.url.netloc.decode("ascii", "replace"))
    if not region_name:
        return
    carries = {name: request.headers.get(name, "") for name in _KEY_HEADERS}
    sentinel = any(value in (SENTINEL, f"Bearer {SENTINEL}") for value in carries.values())
    if not sentinel:
        for name in ("x-amz-date", "x-amz-security-token", "x-amz-content-sha256"):
            request.headers.pop(name, None)
        return
    for name in _SIGNATURE_HEADERS + _KEY_HEADERS:
        request.headers.pop(name, None)
    body = await request.aread()
    keys = access_key()
    for name, value in signed(request.method, str(request.url), body, keys, region_name, service).items():
        request.headers[name] = value


def mantle_route(model_id: str) -> tuple[str, str]:
    """The endpoint (of Mantle's ``provider.json``) and API a model of Mantle's
    is asked on: Claude on Messages, OpenAI's GPT and xAI's Grok on
    Responses, every other on chat completions (magpie ``APIs``,
    ``MantleBase``)."""
    mid = (model_id or "").lower()
    name = mid.split(".", 1)[1] if mid.count(".") and mid.split(".", 1)[0] in (
        "global", "us", "eu", "apac", "jp", "au", "ca", "us-gov") else mid
    if name.startswith("anthropic.claude") or ".claude-" in mid:
        return "anthropic-messages", "anthropic-messages"
    if name.startswith("openai.gpt-") and not name.startswith("openai.gpt-oss"):
        return "openai-responses", "openai-responses"
    if name.startswith("xai.grok"):
        return "openai-responses", "openai-responses"
    return "default", "openai-completions"


def mantle_bases(region_name: str) -> dict[str, str]:
    """Mantle's address in ``region_name`` for each of its endpoints."""
    host = f"https://bedrock-mantle.{region_name}.api.aws"
    return {"default": host + "/v1", "openai-responses": host + "/openai/v1",
            "anthropic-messages": host + "/anthropic"}


def mantle_openai(model: str) -> bool:
    """A model Mantle serves at ``/openai/v1``: OpenAI's closed GPTs and
    xAI's (magpie ``mantleOpenAI``, ``bedrockGPT``)."""
    m = (model or "").lower()
    return ("openai.gpt-" in m and "gpt-oss" not in m) or m.startswith("xai.")


def mantle_base(base: str, model: str, other: bool) -> str:
    """The base a request for ``model`` goes to on Mantle's chat completions
    or Responses, given one ending ``/v1`` or ``/openai/v1``: the prefix
    :func:`mantle_openai` guesses for it, or, ``other``, the one it does not.
    A base ending otherwise is left as it is (magpie ``MantleBase``)."""
    trimmed = (base or "").strip().rstrip("/")
    if not trimmed.endswith("/v1"):
        return base
    root = trimmed[: -len("/v1")]
    root = root.removesuffix("/openai")
    if mantle_openai(model) != other:
        return root + "/openai/v1"
    return root + "/v1"


# Mantle's refusal of a model asked at the prefix that does not serve it
# (magpie ``mantleWrongRoute``), looked for in the first MiB of the answer.
_WRONG_ROUTE = re.compile(r"(?i)(?:isn't|is not|not) supported on this route")
_REFUSAL_BYTES = 1 << 20
# The models Mantle serves at the prefix mantle_base does not guess, per
# host and API, held while the process runs and never written down (magpie
# ``unfit`` under ``mantleRouteKey``).
_learned: set[tuple[str, str, str]] = set()
_learned_lock = threading.Lock()
_ROUTED = (("/chat/completions", "chat"), ("/responses", "responses"))


def _learned_has(key: tuple[str, str, str]) -> bool:
    with _learned_lock:
        return key in _learned


def _learn(key: tuple[str, str, str], learned: bool) -> None:
    with _learned_lock:
        if learned:
            _learned.add(key)
        else:
            _learned.discard(key)


def forget_mantle_routes() -> None:
    """Forget every prefix learned (for tests sharing one process)."""
    with _learned_lock:
        _learned.clear()


def _mantle_call(request: Any) -> tuple[str, str, str, str] | None:
    """The API, base path, API path and model of a request ``mantle_base``
    places: a POST to Mantle's chat completions or Responses."""
    import httpx

    if request.method != "POST" or bedrock_host_scope(request.url.netloc.decode("ascii", "replace"))[1] != "bedrock-mantle":
        return None
    path = request.url.path
    for suffix, api in _ROUTED:
        if path.endswith(suffix):
            try:
                body = json.loads(request.content or b"{}")
            except (httpx.RequestNotRead, ValueError):
                return None
            model = body.get("model") if isinstance(body, dict) else None
            return api, path[: -len(suffix)], suffix, model if isinstance(model, str) else ""
    return None


def _at(request: Any, path: str) -> Any:
    import httpx

    return httpx.Request(request.method, request.url.copy_with(path=path), headers=request.headers,
                         content=request.content, extensions=dict(request.extensions))


async def _refusal(response: Any) -> bytes:
    await response.aread()
    return response.content[:_REFUSAL_BYTES]


async def mantle_send(send: Callable[..., Awaitable[Any]], request: Any, **kwargs: Any) -> Any:
    """Send a request to Mantle at the prefix that serves its model.

    A chat completions or Responses request goes at :func:`mantle_base`'s
    prefix. When Mantle answers it 4xx with "not supported on this route",
    the model is marked as served at the other prefix and asked there once:
    answered there, or refused there for something else, that answer is
    given and the mark kept, so later requests go straight there; refused
    there for its route too, or not answered, the mark is dropped and the
    first refusal given (magpie ``mantleReroute``)."""
    call = _mantle_call(request)
    if call is None:
        return await send(request, **kwargs)
    api, prefix, suffix, model = call
    key = (request.url.host, "mantle-route:" + model, api)
    learned = _learned_has(key)
    response = await send(_at(request, mantle_base(prefix, model, learned) + suffix), **kwargs)
    if response.status_code < 400 or response.status_code >= 500 or not model or learned:
        return response
    if not _WRONG_ROUTE.search((await _refusal(response)).decode("utf-8", "replace")):
        return response
    _learn(key, True)
    try:
        again = await send(_at(request, mantle_base(prefix, model, True) + suffix), **kwargs)
    except Exception:
        again = None
    if again is not None and again.status_code < 400:
        return again
    if again is not None and not _WRONG_ROUTE.search((await _refusal(again)).decode("utf-8", "replace")):
        return again
    if again is not None:
        await again.aclose()
    _learn(key, False)
    return response


def mantle_reroutes(client: Any) -> None:
    """Have ``client`` (one at Mantle's host) send through :func:`mantle_send`."""
    send = client.send

    async def rerouted(request: Any, **kwargs: Any) -> Any:
        return await mantle_send(send, request, **kwargs)

    client.send = rerouted


__all__ = ["MANTLE", "NoAccessKey", "SENTINEL", "access_key", "aws_scope", "bedrock_host_scope",
           "forget_mantle_routes", "has_access_key", "key_of", "mantle_base", "mantle_bases", "mantle_openai", "mantle_reroutes",
           "mantle_route", "mantle_send", "region",
           "sign_request", "signed"]
