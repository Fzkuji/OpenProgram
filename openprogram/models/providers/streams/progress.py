"""Replay boundaries shared by provider attempts, model failover and draft routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .stream_retry import ProviderStreamError

# A Responses text/thinking start may announce an empty placeholder. Host
# tool calls remain drafts until the agent receives a successful final reply.
_DRAFT = frozenset({
    "text_delta", "text_end", "thinking_delta", "thinking_end",
    "toolcall_start", "toolcall_delta", "toolcall_end",
})
_IRREVERSIBLE = frozenset({"servertool_start", "servertool_end", "structured_output_end"})


def event_field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


@dataclass(slots=True)
class StreamProgress:
    """Restart may void a draft. It cannot undo provider work or a published value."""

    visible: bool = False
    _irreversible: bool = False
    _snapshot: Any = field(default=None, repr=False)

    def _inspect_snapshot(self) -> None:
        # Providers may replace, insert or mutate any block, including one
        # earlier than the current delta's index. A positive observation is
        # permanent, even if the same list is later cleared.
        if self._irreversible or self._snapshot is None:
            return
        for block in event_field(self._snapshot, "content") or ():
            if event_field(block, "type") == "serverToolUse":
                self._irreversible = True
                self._snapshot = None
                return

    @property
    def irreversible(self) -> bool:
        # A producer may mutate its last partial and then fail without
        # publishing another event. Recheck it at the replay decision.
        self._inspect_snapshot()
        return self._irreversible

    def observe(self, event: Any) -> str | None:
        kind = event_field(event, "type")
        if kind in _DRAFT:
            self.visible = True
        elif kind == "retry" and event_field(event, "restart"):
            self.visible = False
        if kind in _IRREVERSIBLE:
            self._irreversible = True
            self._snapshot = None
        elif not self._irreversible:
            payload = "message" if kind == "done" else "error" if kind == "error" else "partial"
            snapshot = event_field(event, payload)
            if snapshot is not self._snapshot:
                # Check for a late update before releasing the last reference.
                self._inspect_snapshot()
                self._snapshot = None if self._irreversible else snapshot
            self._inspect_snapshot()
        if self._irreversible and kind == "error":
            error = event_field(event, "error")
            if isinstance(error, dict):
                error.update(error_retryable=False, error_retryable_inferred=False, error_transport_exhausted=True)
            elif hasattr(error, "error_retryable"):
                error.error_retryable = False
                error.error_retryable_inferred = False
                error.error_transport_exhausted = True
        return kind

    @property
    def committed(self) -> bool:
        return self.visible or self.irreversible

    def failure(self, exc: BaseException) -> BaseException:
        if not self.irreversible or not isinstance(exc, Exception) or getattr(exc, "replay_blocked", False):
            return exc
        return ProviderStreamError.block_replay(exc)
