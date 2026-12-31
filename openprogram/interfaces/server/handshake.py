"""What a Worker and a client tell each other about themselves.

A client built from another release than the Worker it reaches (a CLI
installed apart from the App, a remote server) must not guess what the other
side understands. The Worker says who it is when a socket connects (the
``worker_capabilities`` frame, under ``server``) and again in every
``chat_ack``; a ``chat`` command says who sent it (``client``).

``capabilities`` name what a client may rely on; a client keeps its
fallback for anything the Worker does not name:

* the control capabilities (``CONTROL_CAPABILITIES``): a stop never refused
  as stale, a stop that names a send;
* ``structured_output``: a structured reply is in the ``result`` frame's
  ``structured_output`` field, never only in its text;
* ``error_kind``: an ``error`` frame carries ``reason``, ``retryable`` and
  ``kind`` when the runtime classified the failure;
* ``turn_overrides``: a ``chat`` command's ``turn_model``, ``turn_effort``
  and ``turn_permission_mode`` apply to that turn only;
* ``wire_facts``: the ``result`` frame of a turn no one watches carries what
  its requests sent (``models/providers/recording/wire_facts.py``);
* ``no_web``: a ``chat`` command's ``turn_no_web`` runs that turn with no
  web tool and no provider-side search (``openprogram --print --no-web``);
* ``turn_print_controls``: a ``chat`` command's ``turn_max_turns``,
  ``turn_max_budget_usd``, ``turn_fallback_models``, ``turn_allowed_tools``,
  ``turn_disallowed_tools`` and ``turn_append_system_prompt`` apply to that
  turn only;
* ``repeat_send``: a send, function run, retry or edit repeated with its
  ``client_request_id`` is answered ``request_admitted`` with the execution
  of the first one, whatever became of it, and starts nothing
  (``websocket_actions/chat/turn_repeat.py``). A client that does not know
  whether its send arrived repeats the id only to a Worker that names this;
* ``waiting_messages``: a ``chat`` command with ``wait: true`` is kept by the
  Worker while its branch is busy and started when the branch is free
  (``websocket_actions/chat/waiting.py``). A client that has no such Worker
  keeps the message itself, as after ``run_active``;
* ``remote_machine``: another computer's Worker may list this one's
  conversations and forward actions on them here
  (``remote_machines``); a Worker that does not name it is not connected.

* ``read_up_to``: a read mark may carry the time it reads up to
  (``state/store/session/read_marks.py``); a Worker that does not name it
  takes every mark as reading everything;
* ``machine_passage``: a computer paired with this one is reached through it
  at ``/via/<machine>`` (``remote_machines/passage.py``);
* ``my_devices``: a paired computer or phone says which device it is
  (``websocket_actions/my_devices.py``);
* ``device_keys``: it proves its own key there too, and the owner's devices
  share one list (``host/my_devices``). This Worker answers ``/api/auth/hello``
  and ``/api/auth/join`` (``device_doors.py``), and a device's challenge that
  names the address it was asked at. The development version, which is in nobody's list, does not name it.

``host`` is the OpenProgram the Worker serves: its ``name`` (the computer's,
as its owner set it, with the profile when it is not the usual one), its
``system`` (``windows``, ``macos``, ``linux``), and two permanent ids. ``id``
is this OpenProgram's: a client knows it again by this after a restart, an
update, another address or a new pairing. ``machine`` is the computer's, the
same for every profile on it; ``profile`` is this one's name, "" the usual one.
``id`` holds both the profile's identity
(``owner.json``) and the computer, so a data folder copied to another
computer is another OpenProgram there.

``protocol`` is the highest history protocol the Worker serves (a client
asks for one with ``history_version`` on ``load_session``).
"""
from __future__ import annotations

import hashlib
from typing import Any

from openprogram.host._platform.environment import package_version

#: The name a Worker gives itself.
SERVER_NAME = "openprogram-worker"

#: The highest history protocol the Worker serves.
HISTORY_PROTOCOL = 3

#: What a ``chat`` turn's frames carry, beside the control capabilities.
CHAT_CAPABILITIES = ("structured_output", "error_kind", "turn_overrides", "wire_facts",
                     "no_web", "turn_print_controls", "repeat_send", "waiting_messages")

#: What another computer's Worker relies on to list and forward here.
REMOTE_CAPABILITY = "remote_machine"

#: What a client that shows several computers relies on.
COMPUTER_CAPABILITIES = ("read_up_to", "machine_passage", "my_devices", "device_keys")

# The longest name or version a client may give; anything else is dropped.
_FIELD_LIMIT = 64


def host_identity() -> dict[str, str]:
    """The ``host`` of this Worker: ``id``, ``machine``, ``name``, ``system`` and ``profile``."""
    from openprogram.host.machines import here
    from openprogram.runtime.permissions.authority import owner_principal_id
    from openprogram.state.paths import get_active_profile

    machine = here.hardware_id()
    name, profile = here.own_name(), get_active_profile()
    if name and profile:
        name = f"{name} ({'Dev' if profile.lower() == 'dev' else profile})"
    return {
        "id": hashlib.sha256(f"openprogram/worker/{owner_principal_id()}/{machine}".encode()).hexdigest()[:32],
        "machine": machine,
        "name": name,
        "system": here.own_system(),
        "profile": profile or "",
    }


def device_identity() -> dict[str, str]:
    """This OpenProgram as it says who it is to one it is paired with: the ``me`` of ``my_devices``."""
    host = host_identity()
    return {**host, "kind": "computer", "name": host["name"][:_FIELD_LIMIT]}


def is_development(profile: object) -> bool:
    return str(profile or "").lower() == "dev"


def apart() -> bool:
    """The development version has a key of its own and is in nobody's list of devices (``my_devices_exchange.py``)."""
    from openprogram.state.paths import get_active_profile

    return is_development(get_active_profile())


def server_identity() -> dict[str, Any]:
    """Who this Worker is: ``name``, ``version``, ``protocol``, the
    ``capabilities`` a client may rely on, sorted, and its ``host``."""
    from openprogram.runtime.execution.control.submission import CONTROL_CAPABILITIES

    apart_from = {"device_keys"} if apart() else set()
    return {
        "name": SERVER_NAME,
        "version": package_version(),
        "protocol": HISTORY_PROTOCOL,
        "capabilities": sorted({*CONTROL_CAPABILITIES, *CHAT_CAPABILITIES, *COMPUTER_CAPABILITIES,
                                REMOTE_CAPABILITY} - apart_from),
        "host": host_identity(),
    }


def client_identity(cmd: Any) -> dict[str, str] | None:
    """The ``client`` a command names (``name`` and ``version``, short
    strings), or ``None`` when it names none or a malformed one."""
    client = cmd.get("client") if isinstance(cmd, dict) else None
    if not isinstance(client, dict):
        return None
    identity = {key: client[key] for key in ("name", "version")
                if isinstance(client.get(key), str) and 0 < len(client[key]) <= _FIELD_LIMIT}
    return identity if "name" in identity else None


__all__ = ["CHAT_CAPABILITIES", "COMPUTER_CAPABILITIES", "HISTORY_PROTOCOL", "REMOTE_CAPABILITY", "SERVER_NAME",
           "apart", "client_identity", "device_identity", "host_identity", "is_development", "server_identity"]
