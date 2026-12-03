"""The web searches a provider's model ran with its own provider's tool, one usage row each.

After yetone/magpie ``internal/gateway/search_native.go`` (MIT License,
Copyright (c) yetone; cybercaius on Discord: DeepSeek searched and Usage
showed nothing of it). A model searching with its own provider's tool
(Anthropic's ``web_search`` server tool, the Responses API's
``web_search_call``, both read by the adapters as ``ServerToolUse``
blocks) was in no row of the usage ledger. Each such search is written as
a row of its own beside the request's: the agent's (``call_kind
"harness"``), under the provider and its model, ``token_source
"web_search"`` (magpie's ``Source`` search) and no tokens or cost, as its
tokens are the request's. The query is never kept. The usage routes tell
the row as ``kind: "web_search"`` (``status.py``). One reply writes at most
:data:`MAX_ROWS`.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

_log = logging.getLogger(__name__)

#: The most rows one reply writes (magpie ``maxNativeSearchRows``).
MAX_ROWS = 20
#: The ledger's ``token_source`` of a search row.
SOURCE = "web_search"


def count(message: Any) -> int:
    """How many web searches a reply ran by itself (magpie ``searchTally``):
    its ``ServerToolUse`` blocks named ``web_search``, one per id (the
    usage the adapters keep carries no search count of its own)."""
    ids: set[str] = set()
    anon = 0
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", None) != "serverToolUse" or getattr(block, "name", "") != "web_search":
            continue
        ident = str(getattr(block, "id", "") or "")
        if ident:
            ids.add(ident)
        else:
            anon += 1
    return len(ids) + anon


def rows(n: int, *, agent: str, provider: str, model: str, at: Optional[float] = None) -> list[Any]:
    """The ledger rows of ``n`` searches (magpie ``logNativeSearches``)."""
    from openprogram.models.usage.event import UsageEvent
    at = time.time() if at is None else at
    return [UsageEvent(ts=at, call_kind="harness", call_label=agent or "openprogram", provider=provider,
                       model_id=model, tokens_known=True, token_source=SOURCE, cost_source="included")
            for _ in range(min(max(n, 0), MAX_ROWS))]


def record(message: Any, *, agent: str, provider: str, model: str) -> int:
    """Write a row of the usage ledger for each search ``message`` ran with
    its provider's own tool; how many were written."""
    n = count(message)
    if n <= 0:
        return 0
    events = rows(n, agent=agent, provider=provider, model=model)
    try:
        from openprogram.models.usage.ledger import default_ledger
        default_ledger.append_many(events)
    except Exception:  # noqa: BLE001 - the ledger is best effort; the reply is not held for it
        _log.debug("native web search rows not written", exc_info=True)
        return 0
    return len(events)


__all__ = ["MAX_ROWS", "SOURCE", "count", "record", "rows"]
