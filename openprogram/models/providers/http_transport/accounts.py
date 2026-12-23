"""Whose credential a kept connection carries, and when it must not stay open.

A connection is used by one account only. When a credential is removed,
replaced or renewed, the next request has another one and so another
connection; the unused connections of the earlier credential are closed at
once rather than at the end of their idle time.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import hashlib
import logging
from typing import Any

from .provider_loop import ConnectionsClosed, ProviderLoop

_log = logging.getLogger(__name__)

#: The headers that say who pays for a request.
_ACCOUNT = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key", "chatgpt-account-id"})
#: The credential store's events after which another secret may be in use.
_REPLACED = frozenset({"pool_member_added", "pool_member_removed", "refresh_succeeded"})


def digest(secret: str) -> str:
    """What is remembered of a credential: enough to recognize it, not to use it."""
    return hashlib.sha256(secret.encode("utf-8", "surrogateescape")).hexdigest()


def account_of(headers: Iterable[tuple[str | bytes, str | bytes]]) -> frozenset[str]:
    """The digests of what a request's headers say about its account.

    A SigV4 signature is another for every request; its access key id is the account.
    """
    found = set()
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1") if isinstance(raw_name, bytes) else raw_name
        value = raw_value.decode("latin-1") if isinstance(raw_value, bytes) else raw_value
        if name.lower() not in _ACCOUNT or not value:
            continue
        scheme, _, rest = value.partition(" ")
        if scheme.lower() == "bearer":
            value = rest.strip()
        elif scheme.startswith("AWS4-"):
            value = rest.partition("Credential=")[2].partition("/")[0]
        found.add(digest(value))
    return frozenset(found)


def _stored() -> frozenset[str]:
    from openprogram.models.auth.store import get_store

    return frozenset(
        digest(row.payload.auth_value)
        for pool in get_store().list_pools() for row in pool.credentials if row.enabled and row.payload.auth_value
    )


class AccountWatch:
    """Closes the kept connections of credentials the store does not hold any more."""

    def __init__(self, loop: ProviderLoop) -> None:
        from openprogram.models.auth.store import get_store

        self._loop = loop
        self._owners: list[Any] = []
        self._looking: asyncio.Task | None = None
        self._again = False
        self._leave = get_store().subscribe(self._told)

    def add(self, owner: Any) -> None:
        """``owner.keep_accounts(stored)`` is called on the loop when credentials change."""
        self._owners.append(owner)

    def _told(self, event: Any) -> None:
        if str(getattr(event.type, "value", event.type)) in _REPLACED:
            try:
                self._loop.soon(self._look)
            except ConnectionsClosed:
                self._leave()

    def _look(self) -> None:
        if self._looking is not None and not self._looking.done():
            self._again = True
            return
        self._looking = self._loop.start(self._drop())

    async def _drop(self) -> None:
        while True:
            self._again = False
            try:
                stored = await asyncio.to_thread(_stored)
            except Exception:
                _log.warning("the credentials could not be read; kept connections end at their idle time", exc_info=True)
                return
            for owner in self._owners:
                owner.keep_accounts(stored)
            if not self._again:
                return

    async def close(self) -> None:
        self._leave()


__all__ = ["AccountWatch", "account_of", "digest"]
