"""Whether the mesh has to run here now, and until when.

It runs while a computer is paired, a pairing waits, or a relay is configured
or connected (``state.mesh_use`` for what the database says), for
:data:`ASKED_SECONDS` after somebody looked for computers to pair with, and
always with the setting ``mesh.discoverable``. In every other process and
every other minute none of it runs: no socket, no announcement, no
synchronisation, no helper process. ``transport`` holds the connections and
the Worker's control plane the synchronisation; both ask here.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import threading
import time

from openprogram.host._platform import changes
from openprogram.state.mesh_use import USE_TOPIC, mesh_use

#: How long the mesh runs after a request that looks for computers or pairs with one.
ASKED_SECONDS = 300.0

_lock = threading.Lock()
_asked_until = 0.0


@dataclass(frozen=True)
class Need:
    """Whether the mesh has to run, and when that ends by itself (``time.time``; 0 when it does not)."""

    needed: bool
    until: float = 0.0


def asked() -> None:
    """Somebody looks for computers to pair with: this one looks and answers for a while."""
    global _asked_until
    now = time.time()
    with _lock:
        running = _asked_until > now
        _asked_until = now + ASKED_SECONDS
    if not running:
        changes.signal(USE_TOPIC)


def not_asked() -> None:
    """Forget :func:`asked` (tests)."""
    global _asked_until
    with _lock:
        _asked_until = 0.0


def discoverable() -> bool:
    """The setting ``mesh.discoverable``: computers on the local network always find this one."""
    from openprogram.state.user.config import read_config

    section = read_config().get("mesh")
    return bool(isinstance(section, dict) and section.get("discoverable"))


def _relays() -> bool:
    """A relay is named in the environment or was connected by hand."""
    from openprogram.operations.mesh import coordinator

    if os.environ.get("OPENPROGRAM_MESH_RELAY_URLS", "").strip(" ,"):  # relay_client.parse_env_relay_endpoints
        return True
    coord = coordinator._DEFAULT_COORD
    channel = coord.get_relay_rpc() if coord is not None else None
    return bool(channel is not None and channel.get_outbound_relays())


def need() -> Need:
    """Whether the mesh has to run now. Reads the database and the configuration: not for an event loop."""
    now = time.time()
    use = mesh_use(fresh=True)
    if use.peers or use.relays or discoverable() or _relays():
        return Need(True)
    until = max(use.pairing_until, _asked_until)
    return Need(until > now, until if until > now else 0.0)


__all__ = ["ASKED_SECONDS", "Need", "asked", "discoverable", "need", "not_asked"]
