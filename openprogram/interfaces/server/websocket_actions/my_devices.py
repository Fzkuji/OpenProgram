"""``my_devices``: a paired device says which one it is, and this computer answers with itself.

A computer or the phone app sends it once per connection to a Worker that names
the capability ``my_devices``; ``me`` is ``handshake.device_identity`` of a
computer, and the same fields of the phone (its own permanent id, ``kind``
``phone``). The id is kept with the pairing the connection signed in with
(``DeviceRegistry.identify``), so a device paired twice is seen to be one. A
computer whose data folder was copied to it says another id with the pairing of
the first, a profile made from another's data folder another ``profile``: the
answer names the first one (``copy_of``) and the entry stays.
Fields this Worker does not know are ignored.

To a Worker that names ``device_keys`` it also gives its ``key`` and a
``nonce``. The answer is signed with this computer's own key; the device
signs in turn (``bind``), and from then on both send their ``card`` and the
``list`` of the owner's devices with this action
(``my_devices_exchange.py``).

``my_devices_view`` answers with that list as a screen shows it, and this
connection hears every change from then on. ``my_devices_edit`` carries out
what the person decided: at this computer, or on a device of the list. When
this computer leaves the list the page that asked is given the new owner
token (``token``).
"""
from __future__ import annotations

import asyncio
import json
import logging

from openprogram.host._platform.language import Both, said
from openprogram.interfaces.server import my_devices_exchange
from openprogram.interfaces.server.device_access import MEMBER_RE
from openprogram.interfaces.server.handshake import device_identity
from openprogram.interfaces.server.rbac import limited_access
from openprogram.interfaces.server.websocket_actions.replies import request_reference
from openprogram.interfaces.server.ws_delivery import send_to_connection
from openprogram.interfaces.server.ws_errors import OperationError
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

_log = logging.getLogger(__name__)


def _said_here(scope: dict, kind: str) -> bool:
    """Whether the device the frame is about signed in itself.

    A computer connects as one that goes no further; so does a passage
    (``remote_machines.passage``), where a phone's frame arrives under the
    pairing of the computer between."""
    hop = REMOTE_HOP_HEADER.encode("latin-1")
    from_computer = any(name.lower() == hop for name, _ in scope.get("headers") or ())
    return not limited_access(scope) and (kind == "computer" or not from_computer)


async def _reply(ws, data: dict, kind: str = "my_devices") -> None:
    await ws.send_text(json.dumps({"type": kind, "data": data}))


async def handle_my_devices(ws, cmd: dict):
    state = ws.scope["state"]
    if "bind" in cmd:
        await _bind(ws, cmd)
        return
    if "me" not in cmd and any(name in cmd for name in ("card", "list", "mine")):
        if (link := state.get("my_devices")) is not None:
            await asyncio.to_thread(my_devices_exchange.exchange.handle, link, cmd)
        return
    me = cmd.get("me") if isinstance(cmd.get("me"), dict) else {}
    member, kind = me.get("id"), me.get("kind")
    if not isinstance(member, str) or not MEMBER_RE.fullmatch(member) or kind not in ("computer", "phone"):
        raise OperationError("invalid_request", scope="settings")
    if not _said_here(ws.scope, kind):
        raise OperationError("unauthorized", scope="settings")
    device_id = state.get("device_id")
    if device_id is None:
        return  # The owner at this computer, not a paired device.
    devices = ws.scope["app"].state.owner_auth.devices
    said: dict = {}
    profile, name, machine = (value if isinstance(value := me.get(key), str) else ""
                              for key in ("profile", "name", "machine"))
    outcome = await asyncio.to_thread(devices.identify, device_id, member, kind, profile=profile, name=name[:64],
                                      machine=machine)
    if outcome == "different" or "key" in cmd and await asyncio.to_thread(_has_another_key, devices, device_id, cmd["key"]):
        _log.warning("paired device %s is another one than before; the first one is kept", device_id)
        said = await asyncio.to_thread(_copy_of, devices, device_id)
    elif "key" in cmd:
        my_devices_exchange.start(ws.scope["app"])
        try:
            said, state["my_devices_asked"] = await asyncio.to_thread(
                my_devices_exchange.exchange.answer, device_id, cmd)
        except ValueError:
            raise OperationError("invalid_request", scope="settings") from None
    await _reply(ws, {"me": await asyncio.to_thread(device_identity), **said, **request_reference(cmd, "my_devices")})


def _has_another_key(devices, device_id: str, key: object) -> bool:
    return (devices.row(device_id) or {}).get("key", "") not in ("", key)


def _copy_of(devices, device_id: str) -> dict:
    entry = devices.row(device_id)
    return {"copy_of": entry["label"].removeprefix("OpenProgram on ")} if entry and entry["member"] else {}


async def _bind(ws, cmd: dict) -> None:
    """The device proves the key it has named: from here on the connection counts as that device's."""
    from openprogram.interfaces.server import server as _s

    state, loop = ws.scope["state"], asyncio.get_running_loop()
    asked = state.pop("my_devices_asked", None)    # Once.

    def say(data: dict, action: str = "my_devices", last: bool = False):
        text = json.dumps({"type": action, "data": data})
        return asyncio.run_coroutine_threadsafe(ws.send_text(text), loop) if last else send_to_connection(ws, text, loop)

    try:
        if asked is None:
            raise ValueError("nothing was asked")
        link = await asyncio.to_thread(my_devices_exchange.exchange.bound, asked, cmd["bind"], say,
                                       lambda: any(one is ws for one in list(_s._ws_connections)))
    except ValueError:
        raise OperationError("unauthorized", scope="settings") from None
    if link is not None:
        state["my_devices"] = link


async def handle_my_devices_view(ws, cmd: dict):
    ws.scope["state"]["my_devices_view"] = True    # It is told of changes from now on.
    view = await asyncio.to_thread(my_devices_exchange.view)
    await _reply(ws, {**view, **request_reference(cmd, "my_devices_view")}, "my_devices_view")


NOT_HERE = Both("Do this at a computer or in the iPhone app.", "请在电脑上或 iPhone App 中操作。")


def may_decide(scope: dict) -> bool:
    """Whether the one who asks decides about the owner's devices: the owner at this computer, or one of them. Reads
    files."""
    state = scope["state"]
    if state.get("device_id") is None:
        return _said_here(scope, "phone")
    return my_devices_exchange.exchange.may_edit(state.get("my_devices"))


async def handle_my_devices_edit(ws, cmd: dict):
    from openprogram.interfaces.server.owner_auth import renewed_token

    state = ws.scope["state"]
    if not await asyncio.to_thread(may_decide, ws.scope):
        if state.get("device_id") is None:
            raise OperationError("unauthorized", scope="settings")
        await _refuse(ws, cmd, "not_allowed", said(NOT_HERE))
        return
    before = ws.scope["app"].state.owner_auth.token
    try:
        view = await asyncio.to_thread(my_devices_exchange.edit, state.get("my_devices"), cmd)
    except my_devices_exchange.EditError as exc:
        await _refuse(ws, cmd, exc.code, said(exc))
        return
    await _reply(ws, {**view, **renewed_token(ws.scope, before), **request_reference(cmd, "my_devices_edit")},
                 "my_devices_view")


async def _refuse(ws, cmd: dict, code: str, text: str) -> None:
    await _reply(ws, {"status": "error", "error_code": code, "error": text,
                      **request_reference(cmd, "my_devices_edit")}, "my_devices_view")


ACTIONS = {"my_devices": handle_my_devices, "my_devices_edit": handle_my_devices_edit,
           "my_devices_view": handle_my_devices_view}
