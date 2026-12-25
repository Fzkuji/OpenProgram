"""Paired devices: list, rename and revoke them, and mint pairing codes.

* ``GET /api/auth/devices`` — the paired devices, and which one is asking
* ``PATCH /api/auth/devices/{id}`` — rename one
* ``DELETE /api/auth/devices/{id}`` — revoke one; its sockets close. Asked at
  this computer for a device in the list of the owner's devices, it is removed
  from the list too, else it would join again. Asked by a paired device only the
  entry ends: every computer ends its own replaced credential this way. What was
  paired with the codes of the device ends with it, but for what is in the list
* ``POST /api/auth/pairings`` — a single-use code (``mine``: whether the device
  that uses it is the owner's own, false for only this computer), the addresses
  another device can reach (active HTTPS Anywhere first) and the link for each: the first
  address with ``#pair=<code>`` and every other address as ``&via=``
  (``openprogram.host.machines.peer``). A computer that was removed from the
  list first leaves it for good, and the page is given the new owner ``token``

The device credential itself is checked and issued by the owner-auth
middleware (``owner_auth.py``, ``device_access.py``); every route here
already runs as the owner.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

router = APIRouter(tags=["devices"])


class _PairingRequest(BaseModel):
    label: str | None = Field(default=None, max_length=64)
    mine: bool | None = None


class _RenameRequest(BaseModel):
    label: str = Field(min_length=1, max_length=64)


def _auth_state(request: Request):
    return request.app.state.owner_auth


@router.get("/api/auth/devices")
def list_devices(request: Request) -> dict:
    current = (request.scope.get("state") or {}).get("device_id")
    return {"devices": _auth_state(request).devices.list(), "current": current}


@router.patch("/api/auth/devices/{device_id}")
def rename_device(device_id: str, body: _RenameRequest, request: Request) -> Response:
    if not _auth_state(request).devices.rename(device_id, body.label):
        raise HTTPException(status_code=404, detail="device_not_found")
    return Response(status_code=204)


def _remove_from_list(device_id: str, request: Request) -> bool:
    """Take the device of an entry out of the list of the owner's devices; whether it was in and is out now."""
    from openprogram.host.my_devices import rules, store
    from openprogram.interfaces.server.rbac import limited_access

    devices = _auth_state(request).devices
    key = (devices.row(device_id) or {}).get("key")
    state = store.load() if key else None
    if state is None or key not in rules.devices_in(state) - {state.me}:
        return False
    asking = (request.scope.get("state") or {}).get("device_id")
    if asking is not None:
        if (devices.row(asking) or {}).get("kind") == "browser":
            raise HTTPException(status_code=403, detail="not_in_a_browser")
    elif not limited_access(request.scope):
        try:
            store.write(rules.make_remove(state, key, state.me))
            return True
        except store.ListFull:
            raise HTTPException(status_code=409, detail="list_full") from None
    return False


def _heir(devices, device_id: str, request: Request) -> str:
    """The entry of the device that asks, when it ends an older one of its own: what that one let in stays."""
    asking = devices.row((request.scope.get("state") or {}).get("device_id") or "")
    old = devices.row(device_id)
    if not asking or not old or asking["id"] == device_id or asking["kind"] == "browser":
        return ""
    # Right after it was paired again it has not said yet who it is.
    same = not (asking["member"] or asking["key"]) or asking["key"] and asking["key"] == old["key"] or (
        asking["member"] and (asking["member"], asking["profile"]) == (old["member"], old["profile"]))
    return asking["id"] if same else ""


@router.delete("/api/auth/devices/{device_id}")
def revoke_device(device_id: str, request: Request) -> Response:
    from openprogram.host.my_devices import rules, store

    removed = _remove_from_list(device_id, request)
    devices = _auth_state(request).devices
    ended = devices.revoke(device_id, keep=rules.devices_in(store.load()), heir=_heir(devices, device_id, request))
    # With the device its entries may have ended already.
    if not ended and not removed:
        raise HTTPException(status_code=404, detail="device_not_found")
    return Response(status_code=204)


@router.post("/api/auth/pairings")
async def create_pairing(body: _PairingRequest, request: Request) -> dict:
    from openprogram.host.machines.peer import build_link
    from openprogram.interfaces.server import lan_listener, my_devices_exchange
    from openprogram.interfaces.server.owner_auth import renewed_token
    from openprogram.interfaces.server.routes.identity.remote_access import (
        pairing_warnings,
        routes_for_pairing,
    )

    auth = _auth_state(request)
    if lan_listener.configured():
        await lan_listener.apply(auth, request.app)
    # A code ends with the device that asked for it.
    maker, before = (request.scope.get("state") or {}).get("device_id"), auth.token
    if maker is None:
        await asyncio.to_thread(my_devices_exchange.exchange.come_back)
    code, expires_at = auth.devices.create_pairing(body.label, maker=maker, mine=body.mine)
    routes = routes_for_pairing(request)
    warnings = await asyncio.to_thread(pairing_warnings, request, routes)
    result = {
        "code": code,
        "expires_at": expires_at,
        "origins": routes,
        # One link per address, each naming the others: a phone opens the
        # one it can reach; another OpenProgram keeps them all.
        "links": {route: build_link([route, *[r for r in routes if r != route]], code) for route in routes},
        **renewed_token(request.scope, before),
    }
    if warnings:
        result["warnings"] = warnings
    return result
