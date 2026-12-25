"""Remote access: whether other devices reach this computer, and through which addresses.

* ``GET /api/auth/remote-access`` — Same Wi-Fi and anywhere: each one's
  address and whether it is on; anywhere also says what its sidecar
  reports (``state``, the ``login_url`` or ``enable_url`` the owner opens
  next, and when the sign-in ``expires``); ``own`` is the owner's own addresses
* ``PUT /api/auth/remote-access`` — ``{"lan": bool}``, ``{"anywhere": bool}``
  or ``{"own": ["https://…"]}``, every own address that is to stay or be new

The ways in themselves are ``openprogram.host.security.remote_access`` and
``ways_in``. :func:`follow_ways` looks at the addresses every :data:`WATCH`
seconds and the other devices are told when they changed.
Same Wi-Fi is a second listener on the local-network address
(``interfaces/server/lan_listener.py``); anywhere is the embedded Tailscale
sidecar, which writes ``web.anywhere`` and changes the Origins the running
server answers; own addresses are ``web.allowed_origins``. All apply at
once, without a restart. Every route here already runs as the owner.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import threading
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from openprogram.host._platform.language import tr
from openprogram.host.security import remote_access as ways
from openprogram.host.security import ways_in
from openprogram.host.security.backend_endpoint import is_loopback_host
from openprogram.interfaces.server import lan_listener

_log = logging.getLogger(__name__)

router = APIRouter(tags=["devices"])

#: Seconds between two looks at the addresses.
WATCH = 60.0
_own_lock = threading.Lock()


class _Switch(BaseModel):
    lan: bool | None = None
    anywhere: bool | None = None
    own: list[str] | None = None


def _auth(request: Request):
    return request.app.state.owner_auth


async def _lan_state(request: Request) -> dict:
    auth = _auth(request)
    running = await lan_listener.apply(auth, request.app)
    address = running or await asyncio.to_thread(ways.lan_origin, auth.port)
    state: dict[str, object] = {"on": bool(running), "address": address}
    if running and sys.platform == "win32":
        warning = await asyncio.to_thread(ways.lan_firewall_warning, auth.port)
        if warning:
            state["warning"] = warning
    return state


def routes_for_pairing(request: Request) -> list[str]:
    """Every address another device can reach, the active HTTPS Anywhere origin first for browser QR scans."""
    return [way.url for way in ways_now(_auth(request))]


# ---- the addresses now, and who is told when they change --------------------------


def ways_now(auth) -> list[ways_in.Way]:
    """The addresses at which other devices reach this computer now."""
    return ways_in.current(lan_listener.origin(), auth.own_origins)


def _answer_own(auth) -> None:
    """Have the running server answer the own addresses of the config, and no longer one taken out of it."""
    with _own_lock:
        own = frozenset(ways_in.own_configured())
        before = auth.own_origins
        if own == before and own <= auth.effective_origins or not own and not is_loopback_host(auth.bind_host):
            return
        auth.allow_origins(added=own, removed=before - own - {lan_listener.origin(), ways.anywhere.address()})
        auth.own_origins = own


async def announce(app) -> None:
    """Tell ``app.state.ways_changed`` the addresses, when they are not the ones it was told last.

    While Anywhere is still starting nothing is said: its address may come back in a moment, and the other
    devices would have dropped it for nothing."""
    tell = getattr(app.state, "ways_changed", None)
    if tell is None or (await asyncio.to_thread(ways.anywhere.status))["state"] == "starting":
        return
    now = ways_now(app.state.owner_auth)
    if now == getattr(app.state, "ways_told", None):
        return
    try:
        await asyncio.to_thread(tell, now)
        app.state.ways_told = now
    except Exception:  # noqa: BLE001 - told again on the next round
        _log.exception("telling the other devices the new addresses failed")


async def follow_ways(app, stopping: asyncio.Event) -> None:
    """Keep the ways in up to date while the server runs: a computer that joined another network has a new address."""
    auth = app.state.owner_auth
    while not stopping.is_set():
        try:
            await lan_listener.apply(auth, app)
            await asyncio.to_thread(_answer_own, auth)
            await announce(app)
        except Exception:  # noqa: BLE001 - looked at again on the next round
            _log.exception("looking at the addresses of this computer failed")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=WATCH)


def pairing_warnings(request: Request, routes: list[str]) -> list[str]:
    """Diagnostics for pairing routes that may be unreachable from another device."""
    auth = _auth(request)
    bind_host = str(getattr(auth, "bind_host", "") or "").strip()
    lan_active = lan_listener.origin()
    warnings: list[str] = []
    has_lan_http = False

    for route in routes:
        parts = urlsplit(route)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "http" and host and not is_loopback_host(host):
            has_lan_http = True
        if (
            is_loopback_host(bind_host)
            and route != lan_active
            and parts.scheme == "http"
            and port == auth.port
            and host
            and not is_loopback_host(host)
        ):
            warnings.append(
                tr(f"Server is only listening on loopback ({bind_host}:{auth.port}), so {route} is not "
                   "reachable from other devices. Switch on Same Wi-Fi (openprogram remote-access set --lan on) "
                   "or set web.host to 0.0.0.0 and restart.",
                   f"服务器只监听回环地址（{bind_host}:{auth.port}），其他设备无法访问 {route}。请打开“同一 Wi-Fi”"
                   "（openprogram remote-access set --lan on），或把 web.host 设为 0.0.0.0 并重启。")
            )

    if has_lan_http:
        fw_warning = ways.lan_firewall_warning(auth.port)
        if fw_warning:
            warnings.append(fw_warning)

    return warnings


@router.get("/api/auth/remote-access")
async def remote_access(request: Request) -> dict:
    lan, anywhere = await asyncio.gather(_lan_state(request), asyncio.to_thread(ways.anywhere.status))
    await announce(request.app)
    return {"lan": lan, "anywhere": anywhere, "own": sorted(_auth(request).own_origins)}


async def _switch_lan(request: Request, on: bool) -> None:
    auth = _auth(request)
    if on and not await asyncio.to_thread(ways.lan_origin, auth.port):
        raise HTTPException(status_code=409, detail="no_local_network")
    await asyncio.to_thread(lan_listener.remember, on)
    if not await lan_listener.apply(auth, request.app) and on:
        await asyncio.to_thread(lan_listener.remember, False)
        raise HTTPException(status_code=409, detail="lan_port_taken")


def _switch_anywhere(request: Request, on: bool) -> None:
    auth = _auth(request)
    ways.set_anywhere_configured(on)
    if on:
        ways.anywhere.start(auth.port, auth.allow_origins)
    else:
        ways.anywhere.stop()


def _set_own(request: Request, addresses: list[str]) -> None:
    try:
        ways_in.set_own_configured(addresses)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    _answer_own(_auth(request))


@router.put("/api/auth/remote-access")
async def switch_remote_access(body: _Switch, request: Request) -> dict:
    if body.lan is not None:
        await _switch_lan(request, body.lan)
    if body.anywhere is not None:
        await asyncio.to_thread(_switch_anywhere, request, body.anywhere)
    if body.own is not None:
        await asyncio.to_thread(_set_own, request, body.own)
    return await remote_access(request)
