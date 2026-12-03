"""An agent's request masked before the gateway routes it, with request redaction on.

After yetone/magpie ``internal/gateway/redact_phase.go`` (MIT License,
Copyright (c) yetone): magpie masks each request through its gateway
(Settings, Privacy) before routing it, and its watch counts the time toward
neither limit (``noteRedacting``, ``noteMasking``). Here the masking is
OpenProgram's request redaction (``privacy.redact_requests``,
``models/providers/request_hygiene/redaction.py``), which the agent loop
already applies to OpenProgram's own requests: every key, token, password
and email address in the request becomes a placeholder, and the reply's
events get the real values back (:func:`restored`). It runs off the event
loop as one known wait of the held turn (``unrouted.note_masking``), so a
large request is never stopped for it. Off, nothing is done.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional


async def masked(context: Any) -> tuple[Any, Optional[Any]]:
    """``context`` as it goes upstream, and the vault its real values are
    kept in; the context as it came and ``None`` when redaction is off or
    there was nothing to mask."""
    from openprogram.models.providers.request_hygiene.redaction import Vault, redact_context, redaction_enabled
    if not redaction_enabled():
        return context, None
    from .unrouted import note_masking
    done = note_masking()
    try:
        vault = Vault()
        out = await asyncio.to_thread(redact_context, context, vault)
    finally:
        done()
    return (out, vault) if vault else (context, None)


def restored(events: Any, vault: Optional[Any]) -> Any:
    """A provider's events for a masked request, with the real values back."""
    if vault is None:
        return events
    from openprogram.models.providers.request_hygiene.redaction import restoring_stream
    return restoring_stream(events, vault)


__all__ = ["masked", "restored"]
