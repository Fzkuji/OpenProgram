"""Another computer's OpenProgram added as a provider, as the catalogue and
the listing see it.

A custom provider whose address is another OpenProgram's gateway is kept
with ``kind: "openprogram"`` (magpie's Remote magpie, after yetone/magpie
``internal/upstream/remote.go``, MIT License, Copyright (c) yetone). What
reaches it — its gateway's list, its address per API, whether it is this
computer itself — lives in the gateway (``models/gateway/remote_openprogram.py``),
which sits above the catalogue and the listing, and so is the address a
turn of its model goes to when another of the remote's took no connection
(``streaming/stream.py``). They ask it through this port, which the models layer fills when it loads
(``openprogram.models.lower_layers``, through ``models.part_ports``).
Without the gateway's behaviours a remote is an ordinary custom provider.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.models import part_ports

KIND = "openprogram"

_gateway: dict[str, Callable[..., Any]] = part_ports.filled(__name__)


def is_remote(pcfg: Any) -> bool:
    """Whether a provider's config is another computer's OpenProgram."""
    return isinstance(pcfg, dict) and pcfg.get("source") == "custom" and pcfg.get("kind") == KIND


def is_remote_id(provider_id: str) -> bool:
    """Whether the provider ``provider_id`` is another computer's OpenProgram."""
    asks = _gateway.get("is_remote_id")
    return bool(asks(provider_id)) if asks else False


def left_out(provider_id: str, pcfg: dict[str, Any]) -> bool:
    """Whether the remote answered as this computer itself and its models
    are left out (the remote's own ``keep_self`` brings them back)."""
    asks = _gateway.get("left_out")
    return bool(asks(provider_id, pcfg)) if asks else False


def row_base(pcfg: dict[str, Any], row: dict[str, Any]) -> Optional[str]:
    """The address a remote's model is asked on: the gateway path of the API
    its provider speaks there."""
    asks = _gateway.get("row_base")
    return asks(pcfg, row) if asks else None


def fetch_models(provider_id: str, timeout: float = 15.0) -> Any:
    """The remote's enabled models, read from its gateway, as a fetcher
    returns them (``models/listing/fetchers``)."""
    asks = _gateway.get("fetch_models")
    if asks is None:
        return {"ok": False, "error": tr("no gateway to read another OpenProgram", "没有网关可以读取另一个 OpenProgram")}
    return asks(provider_id, timeout)


def describe(base_url: str) -> dict[str, Any]:
    """What an address a custom provider is added with is: ``{"kind",
    "base_url", "key"}`` for another OpenProgram, ``{"error"}`` when it
    cannot be one, ``{}`` for any other server."""
    asks = _gateway.get("describe")
    return dict(asks(base_url) or {}) if asks else {}


def bases(model: Any) -> list[str]:
    """The base URLs a turn of ``model`` is tried at, in turn: the address of
    its remote that last answered first, then its others (magpie
    ``netproxy.WithFailover``); empty for any other model, or a remote with
    one address. A remote's model is asked under its gateway's paths, so a
    model whose base URL has none is no remote's and is never looked up."""
    base_url = str(getattr(model, "base_url", "") or "")
    if "/gateway/" not in base_url:
        return []
    asks = _gateway.get("bases")
    if asks is None:
        return []
    found = list(asks(str(getattr(model, "provider", "") or ""), str(getattr(model, "api", "") or "")) or [])
    return found if len(found) > 1 else []


def answered(model: Any) -> None:
    """A turn of ``model`` was answered at its base URL: the next goes there first."""
    asks = _gateway.get("answered")
    if asks is not None and "/gateway/" in str(getattr(model, "base_url", "") or ""):
        asks(str(getattr(model, "provider", "") or ""), str(model.base_url))


def never_connected(exc: BaseException) -> bool:
    """Whether ``exc`` is a connection that was never made: the address took
    none (refused, unreachable, a name that doesn't resolve, a connect that
    timed out), so nothing of the request reached anyone and it may go to
    another address (magpie ``neverConnected``). An answer, an error among
    them, is the remote's own and moves nothing."""
    import errno
    import socket

    try:
        import httpx
        connect_errors: tuple[type[BaseException], ...] = (httpx.ConnectError, httpx.ConnectTimeout)
    except ImportError:  # pragma: no cover - httpx ships with the providers
        connect_errors = ()
    never = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EADDRNOTAVAIL}
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        if connect_errors and isinstance(current, connect_errors):
            return True
        if isinstance(current, (ConnectionRefusedError, socket.gaierror)):
            return True
        if isinstance(current, OSError) and current.errno in never:
            return True
        current = current.__cause__ or current.__context__
    return False


def added(provider_id: str, found: dict[str, Any]) -> None:
    """A remote was added: what ``describe`` found that the remote needs
    kept (a paired computer's credential) is kept."""
    asks = _gateway.get("added")
    if asks:
        asks(provider_id, found)


def paired_computers() -> list[dict[str, Any]]:
    """Enabled paired OpenProgram computers eligible to serve models here."""
    asks = _gateway.get("paired_computers")
    return list(asks() or []) if asks else []


def pinned_credential(model: Any, opts: Any = None) -> str:
    """Return the pinned credential id on the remote computer for ``model`` in
    the current session, or ``""`` when automatic."""
    base_url = str(getattr(model, "base_url", "") or "")
    if "/gateway/" not in base_url:
        return ""
    asks = _gateway.get("pinned_credential")
    return str(asks(model, opts) or "") if asks else ""


def transport_kind(pcfg: dict[str, Any]) -> str:
    """Return ``"lan"`` or ``"remote"`` for a remote OpenProgram's active route."""
    asks = _gateway.get("transport_kind")
    return str(asks(pcfg) or "") if asks else ""


__all__ = ["KIND", "added", "answered", "bases", "describe", "fetch_models", "is_remote", "is_remote_id", "left_out",
           "never_connected", "paired_computers", "pinned_credential", "row_base", "transport_kind"]
