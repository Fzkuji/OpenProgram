"""Remote access: whether other devices reach this computer, and through which addresses.

* ``GET /api/auth/remote-access`` — Same Wi-Fi and anywhere: each one's
  address and whether it is on; anywhere also says what its sidecar
  reports (``state``, and the ``login_url`` or ``enable_url`` the owner
  opens next)
* ``PUT /api/auth/remote-access`` — ``{"lan": bool}`` or ``{"anywhere": bool}``

The ways in themselves are ``openprogram.host.security.remote_access``.
Same Wi-Fi is a second listener on the local-network address
(``interfaces/server/lan_listener.py``); anywhere is the embedded Tailscale
sidecar, which writes ``web.anywhere`` and changes the Origins the running
server answers. Both apply at once, without a restart. Every route here
already runs as the owner.
"""
from __future__ import annotations

import asyncio
import sys
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from openprogram.host._platform.language import tr
from openprogram.host.security import remote_access as ways
from openprogram.host.security.backend_endpoint import canonicalize_origin, is_loopback_host

router = APIRouter(tags=["devices"])


class _Switch(BaseModel):
    lan: bool | None = None
    anywhere: bool | None = None


def _auth(request: Request):
    return request.app.state.owner_auth


def _canonical(origin: str) -> str:
    try:
        return canonicalize_origin(origin)
    except Exception:
        return ""


async def _lan_state(request: Request) -> dict:
    from openprogram.interfaces.server import lan_listener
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
    """Put the active HTTPS Anywhere origin first for browser QR scans."""
    auth = _auth(request)
    found: list[str] = []
    from openprogram.interfaces.server import lan_listener
    lan = lan_listener.origin()
    if lan:
        found.append(_canonical(lan))
    anywhere = ways.anywhere.address()
    anywhere = _canonical(anywhere) if anywhere else ""
    if anywhere and anywhere in auth.effective_origins and anywhere not in found:
        # A system camera opens only the first URL. Its browser cannot read
        # the fragment's alternate routes until that page has loaded.
        if anywhere.startswith("https://"):
            found.insert(0, anywhere)
        else:
            found.append(anywhere)
    for origin in sorted(auth.effective_origins):
        host = urlsplit(origin).hostname or ""
        if origin not in found and host != "localhost" and not is_loopback_host(host):
            found.append(origin)
    return found


def pairing_warnings(request: Request, routes: list[str]) -> list[str]:
    """Diagnostics for pairing routes that may be unreachable from another device."""
    from openprogram.interfaces.server import lan_listener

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
    return {"lan": lan, "anywhere": anywhere}


async def _switch_lan(request: Request, on: bool) -> None:
    from openprogram.interfaces.server import lan_listener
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


@router.put("/api/auth/remote-access")
async def switch_remote_access(body: _Switch, request: Request) -> dict:
    if body.lan is not None:
        await _switch_lan(request, body.lan)
    if body.anywhere is not None:
        await asyncio.to_thread(_switch_anywhere, request, body.anywhere)
    return await remote_access(request)
