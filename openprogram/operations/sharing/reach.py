"""The addresses of this computer a shared link can name.

``lan`` is the local network. ``tailnet`` is the owner's own Tailscale network:
through the Tailscale app when it runs here, else through the Tailscale built
into OpenProgram while Anywhere is on. Anywhere also answers the internet
(Funnel); a shared link is not served there. The sidecar marks what came from a
device of the tailnet (``Anywhere.from_tailnet``), and only that is.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from openprogram.host.security import remote_access

LAN, TAILNET = "lan", "tailnet"
WAYS = (LAN, TAILNET)

_LAN = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_TAILSCALE = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


@dataclass(frozen=True)
class Reach:
    """Where links are served now: an address of this computer, or ``""``."""

    lan: str = ""
    #: The address of the Tailscale app's network adapter.
    tailnet: str = ""
    #: ``https://<name>.<tailnet>.ts.net`` of the built-in Tailscale.
    builtin: str = ""


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        found = ipaddress.ip_address(str(text or "").partition("%")[0])
    except ValueError:
        return None
    return getattr(found, "ipv4_mapped", None) or found


def in_lan(text: str) -> bool:
    address = _address(text)
    return address is not None and any(address in net for net in _LAN if net.version == address.version)


def in_tailnet(text: str) -> bool:
    address = _address(text)
    return address is not None and any(address in net for net in _TAILSCALE if net.version == address.version)


def tailscale_address() -> str:
    """This computer's address in Tailscale's network, or ``""`` when its app is not connected.

    100.64.0.0/10 is also what some internet providers give out, so an address
    in it counts only when the route to Tailscale's own resolver is not simply
    the route to everywhere, or when Tailscale's IPv6 network is there too.
    """
    found = remote_access.own_address("100.100.100.100") or ""
    if not in_tailnet(found):
        return ""
    if in_tailnet(remote_access.own_address("fd7a:115c:a1e0::53") or ""):
        return found
    return found if found != remote_access.own_address("8.8.8.8") else ""


def here() -> Reach:
    """The addresses now. Reads the network adapters: call it off the event loop."""
    return Reach(lan=remote_access.lan_address(), tailnet=tailscale_address(),
                 builtin=remote_access.anywhere.tailnet_address().rstrip("/"))


def signature() -> tuple[str, ...]:
    """What changes when this computer joins another network. Asks for routes only, so it costs next to nothing."""
    return tuple(remote_access.own_address(probe) or "" for probe in ("8.8.8.8", "192.168.0.1", "100.100.100.100")) + (
        remote_access.anywhere.tailnet_address(),)


__all__ = ["LAN", "TAILNET", "WAYS", "Reach", "here", "in_lan", "in_tailnet", "signature", "tailscale_address"]
