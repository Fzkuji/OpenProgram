"""An agent's request masked before the gateway routes it, unless request redaction is off.

After yetone/magpie ``internal/gateway/redact_phase.go`` (MIT License,
Copyright (c) yetone): magpie masks each request through its gateway
(Settings, Privacy) before routing it, and its watch counts the time toward
neither limit (``noteRedacting``, ``noteMasking``). Here the masking is
OpenProgram's request redaction (``privacy.redact_requests``,
``models/providers/request_hygiene/redaction.py``), which every
model call of OpenProgram applies: every key, token and password in the
request becomes a placeholder, and the reply's events, the tool calls the
agent runs included, get the real values back (:func:`restored`). It runs off the event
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
    from openprogram.models.providers.request_hygiene.redaction import (
        new_vault,
        redact_context,
        redaction_enabled,
    )
    if not redaction_enabled():
        return context, None
    from .unrouted import note_masking
    done = note_masking()
    try:
        vault = new_vault()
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


def holds_secret(body: Any) -> bool:
    """Whether a request's JSON body has something to mask, with request
    redaction on."""
    from openprogram.models.providers.request_hygiene.redaction import collect_secrets, new_vault, redaction_enabled
    if not redaction_enabled():
        return False
    vault = new_vault()
    collect_secrets(body, vault)
    return bool(vault)


__all__ = ["holds_secret", "masked", "restored"]
