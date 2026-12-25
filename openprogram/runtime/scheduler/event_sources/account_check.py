"""Whether an account that event tasks read can be reached, before it is kept."""
from __future__ import annotations

import time
from typing import Any


def reached(account: dict[str, Any]) -> dict[str, Any]:
    """What the account gives: the folders of a mailbox, the size of a calendar, the user of a token.

    ``account`` has its secret. :class:`~.SourceError` says why it cannot be used."""
    if account["kind"] == "mail":
        from .mail import folders

        return {"folders": folders(account)}
    if account["kind"] == "calendar":
        from .calendars import read_address

        now = time.time()
        return {"entries": len(read_address(str(account["secret"]), now, now + 14 * 86400))}
    from . import repository

    return {"user": repository.user_of(str(account["host"]), str(account["secret"]))}


def add(fields: dict[str, Any]) -> dict[str, Any]:
    """Check an account and keep it."""
    from openprogram.state import event_accounts

    found = reached(event_accounts.normalized(fields))
    return {**event_accounts.add(fields), **found}


def update(account_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Check a changed account and keep it; ``KeyError`` when there is none."""
    from openprogram.state import event_accounts

    previous = event_accounts.with_secret(account_id)
    if previous is None:
        raise KeyError(account_id)
    found = reached(event_accounts.normalized(fields, previous))
    return {**event_accounts.update(account_id, fields), **found}


def folders_of(account_id: str) -> list[str]:
    from openprogram.state import event_accounts

    account = event_accounts.with_secret(account_id)
    if account is None or account.get("kind") != "mail":
        raise KeyError(account_id)
    return reached(account)["folders"]


__all__ = ["add", "folders_of", "reached", "update"]
