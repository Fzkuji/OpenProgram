"""Machine WS actions.

list_machines / save_machine / delete_machine / set_machine_enabled /
test_machine / connect_openprogram / merge_machines

``connect_openprogram`` takes the pairing ``link`` another computer's
Settings → Devices → Add device shows, redeems it there and adds that computer as
a machine reached by the method ``openprogram`` (``host.machines.peer``); its
conversations then appear in this computer's lists. A computer that has an
entry keeps it. With ``mine`` false the two are paired and share no list of
devices; it is never more than the device that asks has here itself
(``_mine_for``). One that has lost its data is another OpenProgram on the same
computer: the answer names the earlier entry (``replaces``: ``id``, ``name``)
and changes nothing, since a second user account there looks the same. An
earlier entry of the list is asked about there instead (``my_devices``). So does
an entry whose computer has never said which one it is and cannot be proved to
be this one (``peer.may_be_one``). When
the person says it is the same, ``merge_machines`` (``keep`` the earlier id,
``gone`` the new one) makes one entry of the two, and the earlier device goes
from the list of all of them.

Removing another OpenProgram that is one of my devices removes it from the
list of all of them (``my_devices_exchange``), or it would join again; so only who
may decide about that list removes it. Removing any other also has it forget
this computer; when that cannot be checked, the ``machine_result`` carries ``note``: ``still_listed``.

Replies: ``machines`` (the snapshot: ``items``, each with its one
``connection``, its connection ``status`` and, when commands run on it,
``shell`` with what the shell feature says of it; and ``kinds`` with every
connection method, this computer's own included; ``wsl``: the names of the
installed WSL distributions no machine reaches yet, left out when there are
none), ``machine_result`` (``ok``, ``id``, ``error`` or ``machine``)
and ``machine_test`` (``id``, ``ok``, ``message``); both carry the request's
``action`` and ``request_id``.

Machines are the computers OpenProgram reaches (``openprogram.host.machines``);
a project is a folder on one of them, and its conversations run there.
Every change, a machine's connection state included, is broadcast as
``machines`` so Settings, the sidebar and each open composer refresh. A secret setting never leaves the worker: replies carry
its marker.
"""
from __future__ import annotations

import asyncio
import json
import logging

from openprogram.host._platform.language import Both, said, tr
from openprogram.interfaces.server.websocket_actions.replies import request_reference

_log = logging.getLogger(__name__)


def _snapshot() -> dict:
    from openprogram.host import machines
    from openprogram.host.machines.status import state_of
    from openprogram.state.user.config import read_config
    cfg = read_config()
    items = machines.list_machines(cfg)
    try:
        items += machines.discovered_machines(cfg)
    except Exception:
        # Discovery is optional: the configured machines are listed without it.
        _log.debug("machine discovery failed", exc_info=True)
    snapshot = {
        "items": [_item(machine, state_of(machine)) for machine in items],
        "kinds": [kind.public() for kind in machines.kinds.all_kinds()],
    }
    from openprogram.host.machines.shells import wsl_distributions_to_add
    if names := wsl_distributions_to_add():
        snapshot["wsl"] = names
    return snapshot


def _item(machine, status: dict) -> dict:
    """One machine as Settings and the pickers read it: the device, then what the shell feature says of it."""
    from openprogram.host.backend import shell_for
    data = {**machine.public(), "status": status}
    shell = shell_for(machine)
    if shell is not None:
        data["shell"] = {"remote_files": shell.remote_files, "instance_scope": shell.instance_scope}
    return data


def _broadcast() -> None:
    from openprogram.interfaces.server import server as _s
    _s._broadcast(json.dumps({"type": "machines", "data": _snapshot()}, default=str))


def _machines_changed() -> None:
    """A machine was added, edited, removed or switched: every page hears it, and each remote OpenProgram
    machine is connected or let go to match."""
    _broadcast()
    from openprogram.interfaces.server.remote_machines.links import sync
    sync()


def _status_changed() -> None:
    try:
        _broadcast()
    except Exception:
        # A status callback: the next change broadcasts the list again.
        _log.debug("machine status not broadcast", exc_info=True)


def _listen_for_status() -> None:
    from openprogram.host.machines.status import listeners
    if _status_changed not in listeners:
        listeners.append(_status_changed)


_listen_for_status()


async def _reply(ws, kind: str, data: dict, cmd: dict | None = None) -> None:
    # The answer to a request names it, so a client settles that request and no other.
    if cmd is not None:
        data = {**data, "action": cmd.get("action"), "request_id": cmd.get("request_id")}
    await ws.send_text(json.dumps({"type": kind, "data": data}, default=str))


def _id(cmd: dict) -> str:
    return str(cmd.get("id") or "").strip()


async def handle_list_machines(ws, cmd: dict):
    snapshot = await asyncio.to_thread(_snapshot)
    # A client that adds no machine reads the machines and not the kinds with their settings.
    if isinstance(fields := cmd.get("fields"), list):
        snapshot = {name: value for name, value in snapshot.items() if name in fields}
    await _reply(ws, "machines", {**snapshot, **request_reference(cmd, "list_machines")})


def _save_machine(payload: dict):
    from openprogram.host.machines import save_machine
    return save_machine(payload)


async def handle_save_machine(ws, cmd: dict):
    from openprogram.host.machines import MachineError
    payload = cmd.get("machine") if isinstance(cmd.get("machine"), dict) else {}
    try:
        # A kind may check its connection with one round trip before it is saved.
        machine = await asyncio.to_thread(_save_machine, payload)
    except MachineError as exc:
        await _reply(ws, "machine_result", {"ok": False, "error": said(exc), "id": payload.get("id")}, cmd)
        return
    await _reply(ws, "machine_result", {"ok": True, "id": machine.id, "machine": machine.public()}, cmd)
    _machines_changed()


def _remove_everywhere(key: str, by, may: bool) -> None:
    """Remove a device of the list from all of them, for the owner or their device on the connection ``by``."""
    from openprogram.host.machines import MachineError
    from openprogram.interfaces.server import my_devices_exchange
    from openprogram.interfaces.server.websocket_actions.my_devices import NOT_HERE
    if not may:
        raise MachineError(NOT_HERE)
    try:
        my_devices_exchange.edit(by, {"do": "remove", "key": key})
    except my_devices_exchange.EditError as exc:
        raise MachineError(Both.of(exc)) from None


def _asking(scope: dict) -> tuple:
    """The connection of the owner's device that asks, None at this computer; and whether it decides about the list."""
    from openprogram.interfaces.server.websocket_actions.my_devices import may_decide
    return scope["state"].get("my_devices"), may_decide(scope)


def _delete_machine(machine_id: str, by=None, may: bool = True) -> bool:
    """Remove a machine; False when another OpenProgram was not found and may still list this computer."""
    from openprogram.host.machines import delete_machine, get_machine
    from openprogram.host.machines.peer import is_paired, leave
    from openprogram.interfaces.server import my_devices_exchange
    from openprogram.interfaces.server.remote_machines.links import route_of
    machine = get_machine(machine_id)
    if machine is not None and machine.key and my_devices_exchange.exchange.has(machine.key):
        _remove_everywhere(machine.key, by, may)
        if get_machine(machine_id) is None:
            return True
    left = not is_paired(machine) or leave(machine, route_of(machine.id))
    delete_machine(machine_id)
    return left


def _delete_result(machine_id: str, scope: dict) -> dict:
    from openprogram.host.machines import MachineError
    try:
        left = _delete_machine(machine_id, *_asking(scope))
    except MachineError as exc:
        return {"ok": False, "error": said(exc), "id": machine_id}
    return {"ok": True, "id": machine_id, **({} if left else {"note": "still_listed"})}


async def handle_delete_machine(ws, cmd: dict):
    result = await asyncio.to_thread(_delete_result, _id(cmd), ws.scope)
    await _reply(ws, "machine_result", result, cmd)
    if result["ok"]:
        _machines_changed()


async def handle_set_machine_enabled(ws, cmd: dict):
    from openprogram.host.machines import MachineError, set_enabled
    machine_id = _id(cmd)
    try:
        machine = await asyncio.to_thread(set_enabled, machine_id, cmd.get("enabled") is not False)
    except MachineError as exc:
        await _reply(ws, "machine_result", {"ok": False, "error": said(exc), "id": machine_id}, cmd)
        return
    await _reply(ws, "machine_result", {"ok": True, "id": machine_id, "machine": machine.public()}, cmd)
    _machines_changed()


async def handle_test_machine(ws, cmd: dict):
    from openprogram.host.machines import get_machine
    from openprogram.host.machines.check import check_machine
    machine_id = _id(cmd)
    machine = get_machine(machine_id)
    if machine is None:
        await _reply(ws, "machine_test", {"id": machine_id, "ok": False,
                                          "message": tr(f"Unknown machine {machine_id!r}", f"没有机器 {machine_id!r}")}, cmd)
        return
    ok, message = await asyncio.to_thread(check_machine, machine)
    from openprogram.host.machines.status import note
    note(machine, ok, message)
    await _reply(ws, "machine_test", {"id": machine_id, "ok": ok, "message": said(message)}, cmd)


def _connect(link: str, name: str, mine: bool | None = True):
    from openprogram.host.machines.peer import pair_link
    from openprogram.interfaces.server import server as _s

    return pair_link(link, name=name, mine=mine, own_port=getattr(getattr(_s, "_owner_auth_state", None), "port", None))


def _mine_for(scope: dict, mine: bool) -> bool | None:
    """``mine`` of a computer added by the one who asks: false from a device that is only this computer's, and the
    owner is asked afterwards when it comes from a browser or a device nobody was asked about."""
    if not mine or _asking(scope)[1]:
        return mine
    row = scope["app"].state.owner_auth.devices.row(scope["state"].get("device_id") or "")
    return False if row is not None and row["mine"] is False else None


def _connect_new(link: str, name: str, mine: bool | None = True) -> tuple:
    """The machine, and the entry its computer had before its data was lost, for a computer added now."""
    from openprogram.host.machines import list_machines
    from openprogram.host.machines.peer import may_be_one
    from openprogram.interfaces.server import my_devices_exchange
    if mine:
        my_devices_exchange.exchange.come_back()
    known = list_machines()
    machine = _connect(link, name, mine)
    if any(before.id == machine.id for before in known):
        return machine, None
    return machine, next((before for before in known if may_be_one(before, machine)), None)


def _merge_machines(keep: str, gone: str, by=None, may: bool = True):
    from openprogram.host.machines import MachineError, get_machine
    from openprogram.host.machines.peer import end_stale, may_be_one
    from openprogram.interfaces.server import my_devices_exchange
    from openprogram.interfaces.server.remote_machines.links import merge
    from openprogram.interfaces.server.websocket_actions.my_devices import NOT_HERE
    before, new = get_machine(keep), get_machine(gone)
    if before is None or new is None or (before.id != new.id and not may_be_one(before, new)):
        raise MachineError(Both("These are not two entries of one computer.", "这两个条目不是同一台电脑。"))
    if not may and before.key != new.key and my_devices_exchange.exchange.has(before.key):
        raise MachineError(NOT_HERE)
    machine = merge(before.id, new.id, credential_of=new.id)
    end_stale(machine, machine.connection.get("url"))
    if before.key != machine.key and my_devices_exchange.exchange.has(before.key):
        _remove_everywhere(before.key, by, may)
    return get_machine(machine.id) or machine


def _connect_result(link: str, name: str, mine: bool, scope: dict) -> dict:
    from openprogram.host.machines import MachineError
    from openprogram.host.machines.peer import PairingError
    from openprogram.interfaces.server import my_devices_exchange
    from openprogram.interfaces.server.owner_auth import renewed_token
    token = scope["app"].state.owner_auth.token
    try:
        machine, before = _connect_new(link, name, _mine_for(scope, mine))
    except (PairingError, MachineError) as exc:
        return {"ok": False, "error": said(exc)}
    # An earlier entry of the list is asked about in the list, also at the computer that was added (``_again``).
    listed = before is not None and machine.mine and my_devices_exchange.exchange.has(before.key)
    replaces = {"replaces": {"id": before.id, "name": before.name}} if before is not None and not listed else {}
    return {"ok": True, "id": machine.id, "machine": machine.public(), **replaces, **renewed_token(scope, token)}


def _merge_result(keep: str, gone: str, scope: dict) -> dict:
    from openprogram.host.machines import MachineError
    try:
        machine = _merge_machines(keep, gone, *_asking(scope))
    except MachineError as exc:
        return {"ok": False, "error": said(exc)}
    return {"ok": True, "id": machine.id, "machine": machine.public()}


async def handle_merge_machines(ws, cmd: dict):
    result = await asyncio.to_thread(_merge_result, str(cmd.get("keep") or ""), str(cmd.get("gone") or ""),
                                     ws.scope)
    await _reply(ws, "machine_result", result, cmd)
    if result["ok"]:
        _machines_changed()


async def handle_connect_openprogram(ws, cmd: dict):
    link = str(cmd.get("link") or "")
    if link.strip().startswith("op2p://"):
        from openprogram.interfaces.server.routes.identity.mesh_fabric import _ensure_p2p
        from openprogram.operations.mesh.coordinator import MeshCoordinatorError, get_mesh_coordinator
        from openprogram.operations.mesh.p2p_pairing import P2PPairingError, accept_serverless_p2p_invite

        try:
            coord = get_mesh_coordinator()
            _rpc, p2p = await _ensure_p2p(coord, asyncio.get_running_loop())
            res = await accept_serverless_p2p_invite(coord, p2p, link.strip())
        except (P2PPairingError, MeshCoordinatorError, PermissionError, ValueError, OSError) as exc:
            await _reply(ws, "machine_result", {"ok": False, "error": said(exc)}, cmd)
            return
        await _reply(ws, "machine_result", {"ok": True, "mesh": res}, cmd)
        await asyncio.to_thread(_machines_changed)
        return

    if "#mesh-pair=" in link:
        from openprogram.operations.mesh.coordinator import MeshCoordinatorError, get_mesh_coordinator

        try:
            res = await get_mesh_coordinator().join_remote(link)
        except MeshCoordinatorError as exc:
            await _reply(ws, "machine_result", {"ok": False, "error": said(exc)}, cmd)
            return
        await _reply(ws, "machine_result", {"ok": True, "mesh": res}, cmd)
        await asyncio.to_thread(_machines_changed)
        return

    result = await asyncio.to_thread(_connect_result, link, str(cmd.get("name") or ""), cmd.get("mine") is not False,
                                     ws.scope)
    await _reply(ws, "machine_result", result, cmd)
    if result["ok"]:
        _machines_changed()


async def handle_list_ssh_hosts(ws, cmd: dict):
    """The concrete hosts in ~/.ssh/config, for Add device → SSH server."""
    from openprogram.host.backend.ssh_config import config_hosts
    hosts = await asyncio.to_thread(config_hosts)
    await _reply(ws, "ssh_hosts", {"hosts": hosts}, cmd)


ACTIONS = {
    "connect_openprogram": handle_connect_openprogram,
    "list_ssh_hosts": handle_list_ssh_hosts,
    "list_machines": handle_list_machines,
    "save_machine": handle_save_machine,
    "delete_machine": handle_delete_machine,
    "merge_machines": handle_merge_machines,
    "set_machine_enabled": handle_set_machine_enabled,
    "test_machine": handle_test_machine,
}
