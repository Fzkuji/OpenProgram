"""One request to the API of a GitLab server.

:mod:`openprogram.state.worktree.gitlab_api` decides what is asked and with
which sign-in; this module sends it through the managed client. The server's
certificate is checked against the ones of the operating system, the ones
shipped here and, for a server that signs its own, the one it was added with.
"""
from __future__ import annotations

import os
import ssl
import threading
from collections import OrderedDict
from dataclasses import replace
from typing import Any

CONSUMER = "forge.gitlab.owner"
_MAX_CLIENTS = 4

_lock = threading.Lock()
# Clients by certificate and outbound settings: one page asks about ten times,
# and each new client would read the system's certificates and connect again.
_clients: OrderedDict[tuple[Any, ...], Any] = OrderedDict()


def _client(certificate: str | None) -> Any:
    from openprogram.host.security.outbound_settings import load_outbound_security_config
    from openprogram.host.security.safe_http import safe_client

    security = replace(load_outbound_security_config(CONSUMER), ca_bundle=certificate, system_certificates=True)
    key = (repr(security), os.stat(certificate).st_mtime_ns if certificate else 0)
    with _lock:
        client = _clients.get(key)
        if client is None:
            client = _clients[key] = safe_client("forge.gitlab.owner", security=security)
            while len(_clients) > _MAX_CLIENTS:
                _clients.popitem(last=False)  # a request it still answers goes on
        _clients.move_to_end(key)
    return client


def _certificate_refused(error: BaseException | None) -> str:
    """What is wrong with the certificate, when that is why the connection failed."""
    while error is not None:
        if isinstance(error, ssl.SSLCertVerificationError):
            return str(error.verify_message or error)
        if "CERTIFICATE_VERIFY_FAILED" in str(error):
            return str(error)
        error = error.__cause__ or error.__context__
    return ""


def request(method: str, url: str, headers: dict[str, str], body: bytes | None, *,
            certificate: str | None = None, timeout: float = 30.0) -> tuple[int, dict[str, str], bytes]:
    """Status, headers (names in lower case) and body of the answer.

    Raises ``ssl.SSLCertVerificationError`` when the certificate is not
    trusted and ``ConnectionError`` when there was no answer. An answer that sends
    the request on to another server is not followed: its status is 302 and its
    ``location`` the other address, so that no token goes there.
    """
    import httpx

    from openprogram.host.security.url_policy import URLPolicyError

    try:
        answer = _client(certificate).request(
            method, url, headers={"User-Agent": "OpenProgram", **headers}, content=body, timeout=timeout)
        return answer.status_code, {name.lower(): value for name, value in answer.headers.items()}, answer.content
    except (httpx.HTTPError, URLPolicyError, OSError) as exc:
        if isinstance(exc, URLPolicyError) and ("REDIRECT" in exc.reason or exc.reason == "HTTPS_DOWNGRADE"):
            return 302, {"location": exc.safe_url}, b""
        refused = _certificate_refused(exc)
        if refused:
            raise ssl.SSLCertVerificationError(refused) from exc
        raise ConnectionError(str(exc) or type(exc).__name__) from exc


__all__ = ["CONSUMER", "request"]
