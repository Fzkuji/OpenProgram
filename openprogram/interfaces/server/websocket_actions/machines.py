"""Machine WS actions.

list_machines / save_machine / delete_machine / set_machine_enabled /
test_machine / connect_openprogram

``connect_openprogram`` takes the pairing ``link`` another computer's
Settings → Devices → Add device shows, redeems it there and adds that computer as
a machine reached by the method ``openprogram`` (``host.machines.peer``); its
conversations then appear in this computer's lists.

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

from openprogram.host._platform.language import said, tr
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


async def handle_delete_machine(ws, cmd: dict):
    from openprogram.host.machines import MachineError, delete_machine
    machine_id = _id(cmd)
    try:
        await asyncio.to_thread(delete_machine, machine_id)
    except MachineError as exc:
        await _reply(ws, "machine_result", {"ok": False, "error": said(exc), "id": machine_id}, cmd)
        return
    await _reply(ws, "machine_result", {"ok": True, "id": machine_id}, cmd)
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


def _connect(link: str, name: str):
    from openprogram.host import machines
    from openprogram.host.machines.peer import computer_name, redeem
    from openprogram.interfaces.server import server as _s

    own_port = getattr(getattr(_s, "_owner_auth_state", None), "port", None)
    paired = redeem(link, own_port=own_port)
    connection = {"kind": "openprogram", "url": paired["url"], "token": paired["token"],
                  "device_id": paired["device_id"]}
    if paired["routes"]:
        connection["routes"] = paired["routes"]
    # Pairing again with a computer already here (its pairing was revoked, its
    # link was pasted twice, its address changed) renews that entry and keeps
    # its id and name.
    before = _paired_before(machines, paired.get("host_id") or "", [paired["url"], *paired["routes"]])
    if before is not None:
        return machines.save_machine({"id": before.id, "name": name.strip() or before.name,
                                      "connection": connection})
    # Its address names it until it connects and says its own name (remote_machines/links.py).
    name = name.strip() or computer_name([paired["url"], *paired["routes"]])
    return machines.save_machine({"name": name, "connection": connection})


def _paired_before(machines, host_id: str, routes: list[str]):
    """The entry of the OpenProgram with this permanent id, else the one saved at one of ``routes``, if any.

    An address passes from one computer to another, so an entry known to be
    another OpenProgram is not taken for this one by its address.
    """
    from openprogram.host.machines.peer import is_paired, routes_of

    known = [machine for machine in machines.list_machines() if is_paired(machine)]
    if host_id:
        named = next((machine for machine in known if machine.host_id == host_id), None)
        if named is not None:
            return named
    wanted = set(routes_of({"url": routes[0], "routes": routes[1:]}))
    return next((machine for machine in known
                 if wanted.intersection(routes_of(machine.connection.settings))
                 and not (host_id and machine.host_id)), None)


async def handle_connect_openprogram(ws, cmd: dict):
    from openprogram.host.machines import MachineError
    from openprogram.host.machines.peer import PairingError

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

    try:
        machine = await asyncio.to_thread(_connect, link, str(cmd.get("name") or ""))
    except (PairingError, MachineError) as exc:
        await _reply(ws, "machine_result", {"ok": False, "error": said(exc)}, cmd)
        return
    await _reply(ws, "machine_result", {"ok": True, "id": machine.id, "machine": machine.public()}, cmd)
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
    "set_machine_enabled": handle_set_machine_enabled,
    "test_machine": handle_test_machine,
}
