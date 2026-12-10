"""Backward-compatible re-export of pure-state :mod:`openprogram.state.subagent_envelope`."""
from __future__ import annotations

from openprogram.state.subagent_envelope import (
    READ_ONLY_ALLOWED_TOOLS,
    READ_ONLY_DENIED_TOOLS,
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
    clear_envelope_trackers,
    current_subagent_envelope,
    get_envelope_tracker,
    narrow_envelope,
    register_envelope_tracker,
)

__all__ = [
    "READ_ONLY_ALLOWED_TOOLS",
    "READ_ONLY_DENIED_TOOLS",
    "SubagentBudgetEnvelope",
    "SubagentEnvelopeTracker",
    "bind_subagent_envelope",
    "clear_envelope_trackers",
    "current_subagent_envelope",
    "get_envelope_tracker",
    "narrow_envelope",
    "register_envelope_tracker",
]
