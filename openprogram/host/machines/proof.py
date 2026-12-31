"""Whether the computer at an address is the one that gave a credential, asked before the credential goes there.

An address passes from one computer to another. A Worker keeps the hash of
each device credential it gave and answers a random number with an HMAC under
that hash (``GET /api/auth/challenge?nonce=…&device=…``), so the question
holds nothing a stranger could use and the answer nothing it could make. The
phone app asks the same (``ComputerReach.swift``).

A Worker of 1.16.0 cannot answer: a computer that has never proved itself is
contacted as before. Once one has (``proves`` on its machine entry), an
address that does not prove itself is left out.

One whose own key is known (``host/my_devices/key.py``) is asked with the
address, which goes into the HMAC and which it refuses when it is not one of
its own: a computer at an old address that passes the question on has another.

Design: docs/reference/design/ui/remote-web-access.html
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import ssl
import time
from typing import Any
from urllib.parse import urlsplit

from openprogram.host.machines import here
from openprogram.host.machines.peer import (
    REMOTE_TIMEOUT_SECONDS,
    TIMEOUT_SECONDS,
    is_local_route,
    proxy_for_route,
    routes_of,
)
from openprogram.host.security.backend_endpoint import create_device_challenge_proof

PAIRED, REVOKED, UNKNOWN = "paired", "revoked", "unknown"
#: Seconds a proof holds for the requests that follow each other to one address (``trusted``).
RECENT_SECONDS = 60.0
_CREDENTIAL = re.compile(r"opd1\.([0-9a-f]{16})\.([A-Za-z0-9_-]{43})")
# (address, row) -> when it was proved last.
_recent: dict[tuple[str, str], float] = {}


def row_of(token: str) -> str:
    """The row a device credential has in the list of the computer that gave it; "" when it is none."""
    found = _CREDENTIAL.fullmatch(token)
    return found.group(1) if found else ""


def _machine_of(row: str):
    from openprogram.host.machines import list_machines
    return next((machine for machine in list_machines()
                 if machine.connection is not None and machine.connection.get("device_id") == row), None)


def ask(route: str, token: str, *, timeout: float | None = None, **through: Any) -> str:
    """What the computer at ``route`` proves of the credential: ``paired``, ``revoked`` (it gave it and accepts
    it no more) or ``unknown`` (another computer, or one that cannot prove itself). Raises ``httpx.HTTPError``
    when nothing answers. ``through`` is how the request goes when the caller chose it (``proxy``, ``verify``,
    ``trust_env``)."""
    import httpx

    found = _CREDENTIAL.fullmatch(token)
    if found is None:
        return UNKNOWN
    row, secret = found.groups()
    machine = _machine_of(row)
    nonce = secrets.token_urlsafe(32)
    # Nobody else sits at an address of this computer itself, the end of a tunnel.
    at = {"at": route} if machine is not None and machine.key and not here.is_loopback(urlsplit(route).hostname) else {}
    resolved_timeout = (TIMEOUT_SECONDS if is_local_route(route) else REMOTE_TIMEOUT_SECONDS) if timeout is None else timeout
    options: dict[str, Any] = {"trust_env": False}
    if "proxy" not in through:
        resolved_proxy = proxy_for_route(route)
        if resolved_proxy:
            options["proxy"] = resolved_proxy
    options.update(through)
    if options.get("proxy") is None:
        options.pop("proxy", None)
    if route.startswith("http://") and not options["trust_env"] and "proxy" not in options:
        # Without a context of its own each request loads the trust store.
        options.setdefault("verify", ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    response = httpx.get(f"{route}/api/auth/challenge", params={"nonce": nonce, "device": row, **at},
                         timeout=resolved_timeout, **options)
    try:
        answer = response.json() if response.status_code == 200 else {}
        state, proof = str(answer.get("device")), str(answer.get("proof"))
    except (ValueError, AttributeError):
        return UNKNOWN
    if state not in (PAIRED, REVOKED):
        return UNKNOWN
    expected = create_device_challenge_proof(
        secret_hash=hashlib.sha256(secret.encode("ascii")).hexdigest(), nonce=nonce, state=state, **at)
    if not hmac.compare_digest(expected.encode("ascii"), proof.encode("utf-8")):
        return UNKNOWN
    _recent[(route, row)] = time.monotonic()
    # Elsewhere it may be a computer with a copied data folder: the entry's own may be too old to prove itself.
    if machine is not None and not machine.proves and route in routes_of(machine.connection.settings):
        from openprogram.host.machines import change_entry
        change_entry(machine.id, lambda raw: raw.update(proves=True))
    return state


def prove(route: str, token: str) -> str:
    """``ask``, with ``unknown`` when nothing answers."""
    import httpx

    try:
        return ask(route, token)
    except httpx.HTTPError:
        return UNKNOWN


def admits(route: str, token: str, *, timeout: float | None = None, **through: Any) -> bool:
    """Whether the credential may go to ``route`` now. Raises ``httpx.HTTPError`` when nothing answers there."""
    row = row_of(token)
    if not row or ask(route, token, timeout=timeout, **through) != UNKNOWN:
        return True
    machine = _machine_of(row)
    return machine is None or not machine.proves


def heard(route: str, token: str) -> None:
    """The signed-in connection to ``route`` answered: what it proved when it was made holds from now on again."""
    key = (route, row_of(token))
    if key in _recent:
        _recent[key] = time.monotonic()


def trusted(route: str, token: str, *, timeout: float | None = None, **through: Any) -> bool:
    """``admits`` for one of many requests: a proof holds for ``RECENT_SECONDS``, and a computer that has never
    proved itself is not asked."""
    row = row_of(token)
    if not row or time.monotonic() - _recent.get((route, row), float("-inf")) < RECENT_SECONDS:
        return True
    machine = _machine_of(row)
    return machine is None or not machine.proves or admits(route, token, timeout=timeout, **through)


__all__ = ["PAIRED", "REVOKED", "UNKNOWN", "admits", "ask", "heard", "prove", "row_of", "trusted"]
