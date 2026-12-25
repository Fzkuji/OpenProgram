"""The addresses at which other devices reach this computer now.

``wifi`` is Same Wi-Fi's listener, ``tailscale`` the address of Anywhere, and
``own`` what the owner entered in ``web.allowed_origins``. Not every Origin
the running server answers is one: that of WSL serves the gateway alone.
Everything that names this computer's addresses to another device takes them
from :func:`current`; a further way in is added there.

Design: docs/reference/design/ui/remote-web-access.html
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from openprogram.host.security import remote_access
from openprogram.host.security.backend_endpoint import OwnerAuthError, canonicalize_origin, is_loopback_host


@dataclass(frozen=True)
class Way:
    way: str
    url: str


def _origin(url: object) -> str:
    try:
        origin = canonicalize_origin(url) if isinstance(url, str) else ""
    except OwnerAuthError:
        return ""
    return "" if is_loopback_host(urlsplit(origin).hostname or "") else origin


def origins(urls: Any) -> list[str]:
    """Those of ``urls`` that lead here from another device, each once: no loopback address, nothing invalid."""
    return sorted({_origin(url) for url in urls} - {""}) if isinstance(urls, (list, tuple)) else []


def current(wifi: str, own: Iterable[str]) -> list[Way]:
    """The addresses, each once. ``wifi`` is ``lan_listener.origin()``, handed in by the caller.

    Anywhere comes first: a phone's camera opens only the first link of a code."""
    found: dict[str, str] = {}
    for way, urls in (("tailscale", [remote_access.anywhere.address()]), ("wifi", [wifi]), ("own", list(own))):
        for url in origins(urls):
            found.setdefault(url, way)
    return [Way(way, url) for url, way in found.items()]


def names(url: str, ways: Iterable[Way]) -> bool:
    """Whether ``url`` is one of ``ways``."""
    return bool(origin := _origin(url)) and any(way.url == origin for way in ways)


# ---- own addresses -----------------------------------------------------------------


def _web(config: dict[str, Any]) -> dict[str, Any]:
    web = config.get("web")
    return web if isinstance(web, dict) else {}


def own_configured() -> list[str]:
    from openprogram.state.user.config import read_config

    return origins(_web(read_config()).get("allowed_origins"))


def set_own_configured(addresses: list[str]) -> None:
    """Make these the own addresses; other entries of ``web.allowed_origins`` stay.

    ``ValueError`` when a new one is not an https address of another host than loopback, and when none is left
    though ``web.host`` needs one: the server would not start again."""
    from openprogram.state.files.private import PrivateAtomicWriteError
    from openprogram.state.user.config import update_config

    def mutate(config: dict[str, Any]) -> None:
        web = config["web"] = _web(config)
        entries = web.get("allowed_origins")
        entries = entries if isinstance(entries, list) else []
        wanted = [_origin(address.strip().rstrip("/")) for address in addresses]
        if not all(url and (url.startswith("https://") or url in origins(entries)) for url in wanted):
            raise ValueError("own_address_invalid")
        entries = [*(entry for entry in entries if not _origin(entry)), *dict.fromkeys(wanted)]
        if not entries and not is_loopback_host(str(web.get("host") or "127.0.0.1")):
            raise ValueError("own_address_needed")
        web["allowed_origins"] = entries

    try:
        update_config(mutate)
    except PrivateAtomicWriteError as exc:
        if isinstance(exc.__cause__, ValueError):
            raise exc.__cause__ from None
        raise


__all__ = ["Way", "current", "names", "origins", "own_configured", "set_own_configured"]
