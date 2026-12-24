"""Where authorization servers of large makers differ from what the MCP SDK expects.

The SDK follows the MCP specification. Google and Microsoft run sign-in
services older than it:

  * Google gives a "Web application" client a refresh token only when it is
    asked for offline access, and again only with a new consent.
  * Microsoft Entra ID publishes one metadata document for every organization,
    whose ``issuer`` is a template, and refuses a request that names both a
    ``resource`` and a ``scope`` (AADSTS9010010).

Each rule is bound to the maker's own host.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

GOOGLE_HOST = "accounts.google.com"
ENTRA_HOSTS = frozenset({"login.microsoftonline.com", "login.microsoftonline.us", "login.partner.microsoftonline.cn"})
#: Stands for the organization in the ``issuer`` of Entra's shared metadata.
_ENTRA_TENANT = "{tenantid}"


def host_of(url: str | None) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def takes_resource(auth_server_url: str | None) -> bool:
    """Whether the authorization server accepts ``resource`` (RFC 8707) beside a scope."""
    return host_of(auth_server_url) not in ENTRA_HOSTS


def authorization_address(url: str) -> str:
    """The sign-in page's address with what its maker needs for a lasting
    sign-in, and to let the user choose the account: without it the maker takes
    the one the browser is signed in with."""
    host = host_of(url)
    if host != GOOGLE_HOST and host not in ENTRA_HOSTS:
        return url
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if host == GOOGLE_HOST:
        query.setdefault("access_type", "offline")
        query.setdefault("prompt", "select_account consent")
    else:
        query.setdefault("prompt", "select_account")
    return urlunsplit(parts._replace(query=urlencode(query)))


def metadata_answer(answer: httpx.Response, auth_server_url: str | None) -> httpx.Response:
    """``answer``, Entra's shared metadata with the issuer it was asked for."""
    if answer.status_code != 200 or host_of(auth_server_url) not in ENTRA_HOSTS:
        return answer
    try:
        asked = str(answer.request.url)
        if host_of(asked) != host_of(auth_server_url) or "/.well-known/" not in asked:
            return answer
        document = json.loads(answer.content)
    except (RuntimeError, ValueError):  # no request, not read, no JSON: the SDK judges it
        return answer
    if not isinstance(document, dict) or _ENTRA_TENANT not in str(document.get("issuer") or ""):
        return answer
    document["issuer"] = str(auth_server_url)
    return httpx.Response(200, json=document, request=answer.request)


__all__ = ["authorization_address", "host_of", "metadata_answer", "takes_resource"]
